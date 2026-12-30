"""Feature request voting board, moderation, merge and privacy regressions (#2162)."""

from __future__ import annotations

import importlib.util
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.services import gdpr_service, request_rate_limit


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
    email: str | None = None,
) -> tuple[str, dict[str, str]]:
    user_id = str(uuid.uuid4())
    address = email or f"test_feature_{user_id.replace('-', '')}@example.com"
    token = f"test_sess_feature_{uuid.uuid4().hex}"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, 'Feature User', :role, true, 'pro', 'active', false)"
        ),
        {"id": user_id, "email": address, "role": role},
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


async def _create_tenant(
    db: AsyncSession,
    owner_id: str,
    *,
    slug: str | None = None,
    members: list[str] | None = None,
) -> str:
    tenant_id = str(uuid.uuid4())
    tenant_slug = slug or f"test-fr-{tenant_id[:8]}"
    await db.execute(
        text(
            "INSERT INTO tenants (id, slug, name, owner_id, plan_id, max_members, active) "
            "VALUES (:id, :slug, 'Feature Tenant', :owner, 'agency', 20, true)"
        ),
        {"id": tenant_id, "slug": tenant_slug, "owner": owner_id},
    )
    member_ids = members if members is not None else [owner_id]
    if owner_id not in member_ids:
        member_ids.append(owner_id)
    for member_id in member_ids:
        await db.execute(
            text(
                "INSERT INTO tenant_members (tenant_id, user_id, role) "
                "VALUES (:tid, :uid, :role)"
            ),
            {"tid": tenant_id, "uid": member_id, "role": "admin" if member_id == owner_id else "member"},
        )
    await db.commit()
    return tenant_id


async def _create_request(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    title: str = "Add a citation export shortcut",
    body: str = "It would help to export citations directly from the reference panel.",
    visibility: str = "public",
    tenant_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"title": title, "body": body, "visibility": visibility}
    if tenant_id is not None:
        payload["tenant_id"] = tenant_id
    response = await client.post("/feature-requests", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


async def _vote(
    client: AsyncClient, headers: dict[str, str], request_id: str
) -> dict[str, Any]:
    response = await client.post(f"/feature-requests/{request_id}/vote", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _admin_patch(
    client: AsyncClient,
    headers: dict[str, str],
    request_id: str,
    expected_version: int,
    *,
    reason: str = "Moderating the feature board",
    **changes: Any,
):
    payload = {
        "expected_version": expected_version,
        "reason": reason,
        **changes,
    }
    return await client.patch(
        f"/admin/feature-requests/{request_id}", json=payload, headers=headers
    )


@pytest.fixture(autouse=True)
async def _clean_feature_board(db_session: AsyncSession):
    await db_session.execute(text("DELETE FROM feature_request_votes"))
    await db_session.execute(
        text("UPDATE feature_requests SET merged_into_request_id = NULL")
    )
    await db_session.execute(text("DELETE FROM feature_requests"))
    await db_session.commit()
    yield
    await db_session.rollback()
    await db_session.execute(text("DELETE FROM feature_request_votes"))
    await db_session.execute(
        text("UPDATE feature_requests SET merged_into_request_id = NULL")
    )
    await db_session.execute(text("DELETE FROM feature_requests"))
    await db_session.commit()


async def test_public_board_listing_detail_sort_filter_pagination_and_no_pii(
    client: AsyncClient, db_session: AsyncSession
):
    author_id, author_headers = await _create_user(db_session)
    voter1_id, voter1_headers = await _create_user(db_session)
    voter2_id, voter2_headers = await _create_user(db_session)
    owner_id, owner_headers = await _create_user(db_session)
    member_id, member_headers = await _create_user(db_session)
    outsider_id, outsider_headers = await _create_user(db_session)
    admin_id, admin_headers = await _create_user(db_session, role="admin")
    tenant_id = await _create_tenant(
        db_session, owner_id, members=[member_id]
    )

    first = await _create_request(
        client, author_headers, title="First public feature request"
    )
    second = await _create_request(
        client, author_headers, title="Second public feature request"
    )
    tenant_req = await _create_request(
        client,
        owner_headers,
        title="Tenant scoped feature request",
        visibility="tenant",
        tenant_id=tenant_id,
    )

    await _vote(client, voter1_headers, first["id"])
    await _vote(client, voter2_headers, first["id"])
    await _vote(client, author_headers, second["id"])

    # Closed list filter and soft delete are excluded from the public board.
    closed = await _create_request(
        client, author_headers, title="Closed public feature request"
    )
    patched = await _admin_patch(
        client, admin_headers, closed["id"], 1, status="completed"
    )
    assert patched.status_code == 200, patched.text
    deleted = await _create_request(
        client, author_headers, title="Deleted public feature request"
    )
    delete_resp = await client.request(
        "DELETE",
        f"/admin/feature-requests/{deleted['id']}",
        json={"expected_version": 1, "reason": "Duplicate test cleanup", "confirm": True},
        headers=admin_headers,
    )
    assert delete_resp.status_code == 200, delete_resp.text

    listing = await client.get("/feature-requests")
    assert listing.status_code == 200, listing.text
    body = listing.json()
    ids = {item["id"] for item in body["items"]}
    assert {first["id"], second["id"], closed["id"]} <= ids
    assert tenant_req["id"] not in ids
    assert deleted["id"] not in ids
    assert body["sort"] == "top"
    assert body["total"] == 3
    assert body["items"][0]["id"] == first["id"]
    assert body["items"][0]["vote_count"] == 2
    assert body["items"][0]["viewer_has_voted"] is False
    for item in body["items"]:
        for forbidden in (
            "author_user_id",
            "tenant_id",
            "email",
            "moderated_by",
            "version",
            "deleted_at",
        ):
            assert forbidden not in item
    text_body = json.dumps(body)
    for secret in (author_id, voter1_id, tenant_id, "test_feature_"):
        assert secret not in text_body

    new_sorted = await client.get("/feature-requests", params={"sort": "new"})
    assert new_sorted.status_code == 200
    timestamps = [item["created_at"] for item in new_sorted.json()["items"]]
    assert timestamps == sorted(timestamps, reverse=True)

    filtered = await client.get("/feature-requests", params={"status": "planned"})
    assert filtered.status_code == 200
    assert filtered.json()["items"] == []
    completed = await client.get("/feature-requests", params={"status": "completed"})
    assert [item["id"] for item in completed.json()["items"]] == [closed["id"]]
    assert (await client.get("/feature-requests", params={"status": "bogus"})).status_code == 422

    page1 = await client.get("/feature-requests", params={"limit": 1, "offset": 0})
    page2 = await client.get("/feature-requests", params={"limit": 1, "offset": 1})
    assert len(page1.json()["items"]) == 1
    assert page1.json()["has_more"] is True
    assert page1.json()["next_offset"] == 1
    assert page1.json()["items"][0]["id"] != page2.json()["items"][0]["id"]

    # Authenticated viewer flags are scoped to the caller.
    viewer_list = await client.get("/feature-requests", headers=voter1_headers)
    first_item = next(item for item in viewer_list.json()["items"] if item["id"] == first["id"])
    assert first_item["viewer_has_voted"] is True
    assert (await client.get("/feature-requests", headers=outsider_headers)).json()["items"]

    # Detail is public without author/tenant identifiers.
    detail = await client.get(f"/feature-requests/{first['id']}")
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert detail_body["id"] == first["id"]
    assert detail_body["vote_count"] == 2
    assert detail_body["viewer_has_voted"] is False
    assert "author_user_id" not in detail_body
    assert "tenant_id" not in detail_body
    assert author_id not in detail.text and tenant_id not in detail.text

    # Tenant request detail is non-disclosing for anonymous and outsiders.
    for headers in (None, outsider_headers):
        kwargs = {"headers": headers} if headers else {}
        hidden = await client.get(f"/feature-requests/{tenant_req['id']}", **kwargs)
        assert hidden.status_code == 404
    member_detail = await client.get(
        f"/feature-requests/{tenant_req['id']}", headers=member_headers
    )
    assert member_detail.status_code == 200, member_detail.text
    assert member_detail.json()["visibility"] == "tenant"
    assert "tenant_id" not in member_detail.json()
    assert "author_user_id" not in member_detail.json()

    # Member-scoped tenant list includes requests only for members' tenants.
    member_tenant_list = await client.get(
        "/feature-requests/tenant", headers=member_headers
    )
    assert member_tenant_list.status_code == 200, member_tenant_list.text
    assert [item["id"] for item in member_tenant_list.json()["items"]] == [tenant_req["id"]]
    assert member_tenant_list.json()["total"] == 1
    assert "tenant_id" not in member_tenant_list.json()["items"][0]
    outsider_tenant_list = await client.get(
        "/feature-requests/tenant", headers=outsider_headers
    )
    assert outsider_tenant_list.status_code == 200
    assert outsider_tenant_list.json()["items"] == []
    assert outsider_tenant_list.json()["total"] == 0
    assert (await client.get("/feature-requests/tenant")).status_code == 401

    # Tenant votes are member-only and counts stay scoped.
    voted = await _vote(client, member_headers, tenant_req["id"])
    assert voted["vote_count"] == 1
    outsider_vote = await client.post(
        f"/feature-requests/{tenant_req['id']}/vote", headers=outsider_headers
    )
    assert outsider_vote.status_code == 404
    unknown = await client.get(f"/feature-requests/{uuid.uuid4()}")
    assert unknown.status_code == 404


@pytest.mark.parametrize(
    "bad_text",
    [
        "Contact me at person@example.com for details",
        "Call +1 415 555 1234 when this ships",
        "Use token=supersecret123456 for access",
        "sk_live_abcdefgh12345678 is in my config",
        "sk-proj-AbCdEfGhIjKlMnOpQrStUvWx is in my config",
        "sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWx is in my config",
        "whsec_abcdefghijklmnop12345678 is in my config",
        "rk_live_abcdefgh12345678 is in my config",
        "postgres://admin:hunter2@localhost:5432/latexy",
        "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz012345",
        "OPENAI_API_KEY=abc123def456ghi in env",
        "client_secret=Zx9kQm2pLs8vT4 in env",
        "access_token=abc123def456 in env",
        "refresh_token: abc123def456 in env",
        "GITHUB_TOKEN=abc123def456 in env",
        "DB_PASSWORD=hunter2!! in env",
        "my_password: s3cretpass in env",
        "AWS_SECRET_ACCESS_KEY=abc123def456 in env",
        "clientSecret=Zx9kQm2pLs8vT4 in env",
        "accessToken=abc123def456 in env",
        "PGPASSWORD=hunter22 in env",
        "userPassword=abc123def456 in env",
        "githubToken=abc123def456 in env",
        "apiToken=abc123def456 in env",
        "clientSecretKey=abc123def456 in env",
        "-----BEGIN RSA PRIVATE KEY----- leaked",
        "<script>alert('xss')</script> should fail",
        "<svg/onload=alert(1)> should fail",
        "<input autofocus onfocus=alert(1)> should fail",
        "<img src=x ismap> should fail",
        "<!DOCTYPE html> should fail",
        "<img alt src=x onerror=alert(1)> should fail",
        "<img src=x contenteditable onerror=alert(1)> should fail",
        "<div data-x onclick=alert(1)> should fail",
        "<img itemprop src=x onerror=alert(1)> should fail",
        "<input required autocomplete=off> should fail",
        "C:\\x\\begin{document} should fail",
        "C:\\documentclass{article} should fail",
        "A:\\section{Intro} should fail",
        "C:\\x\\section*{Intro} should fail",
        "C:\\x\\v{a} should fail",
        "Drive C:\\ notes\n\\maketitle \\newpage \\noindent hello should fail",
        "\\documentclass{article} should fail here",
        "hello\x00world with a control character",
        "My phone is +44 20 7946 0958 please call",
    ],
)
async def test_create_rejects_unsafe_free_text(
    client: AsyncClient, db_session: AsyncSession, bad_text: str
):
    _, headers = await _create_user(db_session)
    response = await client.post(
        "/feature-requests",
        json={"title": "Unsafe body test", "body": bad_text, "visibility": "public"},
        headers=headers,
    )
    assert response.status_code == 422, response.text


@pytest.mark.parametrize(
    "safe_text",
    [
        "Compare dates like 2024-01-01 to 2025-02-02 before shipping this chart.",
        "Inline notes use a<b or x > y in plain text without markup.",
        "Export to C:\\Users\\me\\resumes fails for this reason.",
        "Downloads: 2024 2025 2026 should be analyzed together.",
        "Export path D:\\new\\items\\par works on Windows.",
        "Export path C:\\work\\begin works on Windows.",
        "Export path C:\\Program Files\\app\\item works on Windows.",
        "Tokens: 5000+ per request is our budget.",
        "max_tokens=4096 for the reasoning model.",
        "Tokenizer: tiktoken-based tokenization note.",
    ],
)
async def test_create_allows_plain_dates_and_comparisons(
    client: AsyncClient, db_session: AsyncSession, safe_text: str
):
    _, headers = await _create_user(db_session)
    response = await client.post(
        "/feature-requests",
        json={
            "title": "Safe plain text request",
            "body": safe_text,
            "visibility": "public",
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text


async def test_create_rejects_html_regex_dos_payload(
    client: AsyncClient, db_session: AsyncSession
):
    import time

    _, headers = await _create_user(db_session)
    for body, expected_status in (
        ("<a a=" + "1/a=" * 22 + "1!>", 422),
        ("<a " + 'a=""/a="" ' * 14 + "!", 201),
        ("token-" * 666, 201),
    ):
        started = time.perf_counter()
        response = await client.post(
            "/feature-requests",
            json={
                "title": "ReDoS regression check",
                "body": body,
                "visibility": "public",
            },
            headers=headers,
        )
        elapsed = time.perf_counter() - started
        assert response.status_code == expected_status, response.text
        assert elapsed < 1.0, f"markup validation took too long: {elapsed:.3f}s"


async def test_create_auth_validation_normalization_and_tenant_scope(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    anonymous = await client.post(
        "/feature-requests",
        json={
            "title": "Anonymous feature request",
            "body": "Anonymous submissions must require an authenticated account.",
        },
    )
    assert anonymous.status_code == 401

    user_id, headers = await _create_user(db_session)
    created = await client.post(
        "/feature-requests",
        json={
            "title": "  Add   citation\n export  ",
            "body": "  First line with trailing space   \r\n\r\n\r\n\r\nSecond line.\n",
            "visibility": "public",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    created_body = created.json()
    assert created_body["title"] == "Add citation export"
    assert created_body["body"] == "First line with trailing space\n\n\nSecond line."
    assert created_body["status"] == "open"
    assert created_body["vote_count"] == 0
    assert created_body["viewer_has_voted"] is False
    for forbidden in ("author_user_id", "tenant_id", "email"):
        assert forbidden not in created_body
    row = (
        await db_session.execute(
            text(
                "SELECT author_user_id, status, visibility, tenant_id, version "
                "FROM feature_requests WHERE id = :id"
            ),
            {"id": created_body["id"]},
        )
    ).mappings().one()
    assert str(row["author_user_id"]) == user_id
    assert row["status"] == "open"
    assert row["visibility"] == "public"
    assert row["tenant_id"] is None
    assert row["version"] == 1

    for payload in (
        {"title": "four", "body": "A valid body that is quite long enough."},
        {"title": "x" * 161, "body": "A valid body that is quite long enough."},
        {"title": "Valid title", "body": "too short"},
        {"title": "Valid title", "body": "x" * 4001},
        {"title": "Valid title", "body": "A valid body that is quite long enough.", "extra": 1},
    ):
        response = await client.post(
            "/feature-requests", json={**payload, "visibility": "public"}, headers=headers
        )
        assert response.status_code == 422, (payload, response.text)

    tenant_id = await _create_tenant(db_session, user_id, members=[])
    other_id, other_headers = await _create_user(db_session)
    await db_session.execute(
        text(
            "DELETE FROM tenant_members WHERE tenant_id = :tid AND user_id = :uid"
        ),
        {"tid": tenant_id, "uid": user_id},
    )
    await db_session.commit()
    not_member = await client.post(
        "/feature-requests",
        json={
            "title": "Tenant feature without membership",
            "body": "This tenant request must be rejected for non-members.",
            "visibility": "tenant",
            "tenant_id": tenant_id,
        },
        headers=other_headers,
    )
    assert not_member.status_code == 404

    # Tenant visibility requires tenant_id; public must not accept it.
    missing_tenant = await client.post(
        "/feature-requests",
        json={
            "title": "Tenant feature missing scope",
            "body": "Tenant visibility requires a tenant identifier value.",
            "visibility": "tenant",
        },
        headers=headers,
    )
    assert missing_tenant.status_code == 422
    public_with_tenant = await client.post(
        "/feature-requests",
        json={
            "title": "Public feature with tenant",
            "body": "Public requests must not carry a tenant identifier.",
            "visibility": "public",
            "tenant_id": tenant_id,
        },
        headers=headers,
    )
    assert public_with_tenant.status_code == 422

    # Membership is resolved server-side after re-adding the member.
    await db_session.execute(
        text(
            "INSERT INTO tenant_members (tenant_id, user_id, role) "
            "VALUES (:tid, :uid, 'member')"
        ),
        {"tid": tenant_id, "uid": user_id},
    )
    await db_session.commit()
    tenant_request = await _create_request(
        client,
        headers,
        title="Member tenant feature request",
        body="Members can create requests scoped to their own tenant.",
        visibility="tenant",
        tenant_id=tenant_id,
    )
    assert tenant_request["visibility"] == "tenant"
    assert "tenant_id" not in tenant_request
    row = (
        await db_session.execute(
            text("SELECT tenant_id FROM feature_requests WHERE id = :id"),
            {"id": tenant_request["id"]},
        )
    ).mappings().one()
    assert str(row["tenant_id"]) == tenant_id
    unknown_tenant = await client.post(
        "/feature-requests",
        json={
            "title": "Unknown tenant feature request",
            "body": "An unknown tenant id must be rejected safely.",
            "visibility": "tenant",
            "tenant_id": str(uuid.uuid4()),
        },
        headers=headers,
    )
    assert unknown_tenant.status_code == 404

    # Route rate limit rejects when the shared helper returns false.
    from app.api import feature_requests_routes

    async def _deny(*_args, **_kwargs):
        return False

    monkeypatch.setattr(feature_requests_routes, "allow_fixed_window_rate_limit", _deny)
    limited = await client.post(
        "/feature-requests",
        json={
            "title": "Rate limited feature request",
            "body": "The rate limiter should stop this create attempt.",
            "visibility": "public",
        },
        headers=headers,
    )
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers

    async def _allow(*_args, **_kwargs):
        return True

    monkeypatch.setattr(feature_requests_routes, "allow_fixed_window_rate_limit", _allow)
    vote_limited = await client.post(
        f"/feature-requests/{tenant_request['id']}/vote", headers=headers
    )
    assert vote_limited.status_code == 200


async def test_voting_one_per_user_idempotent_counts_and_closed_merged_rejections(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    _, author_headers = await _create_user(db_session)
    voter1_id, voter1_headers = await _create_user(db_session)
    voter2_id, voter2_headers = await _create_user(db_session)
    _, admin_headers = await _create_user(db_session, role="admin")

    request = await _create_request(client, author_headers)
    request_id = request["id"]

    anonymous_vote = await client.post(f"/feature-requests/{request_id}/vote")
    assert anonymous_vote.status_code == 401

    first_vote = await _vote(client, voter1_headers, request_id)
    assert first_vote["vote_count"] == 1
    assert first_vote["viewer_has_voted"] is True
    assert first_vote["already_voted"] is False
    repeat_vote = await _vote(client, voter1_headers, request_id)
    assert repeat_vote["vote_count"] == 1
    assert repeat_vote["viewer_has_voted"] is True
    assert repeat_vote["already_voted"] is True
    stored_votes = await db_session.scalar(
        text("SELECT count(*) FROM feature_request_votes WHERE request_id = :rid"),
        {"rid": request_id},
    )
    assert stored_votes == 1

    second_vote = await _vote(client, voter2_headers, request_id)
    assert second_vote["vote_count"] == 2
    assert second_vote["already_voted"] is False

    viewer_detail = await client.get(
        f"/feature-requests/{request_id}", headers=voter1_headers
    )
    assert viewer_detail.json()["vote_count"] == 2
    assert viewer_detail.json()["viewer_has_voted"] is True
    anonymous_detail = await client.get(f"/feature-requests/{request_id}")
    assert anonymous_detail.json()["vote_count"] == 2
    assert anonymous_detail.json()["viewer_has_voted"] is False

    # No unvote endpoint was added.
    assert (
        await client.delete(f"/feature-requests/{request_id}/vote", headers=voter1_headers)
    ).status_code == 405

    # Closed statuses reject voting.
    closed = await _admin_patch(
        client, admin_headers, request_id, 1, status="completed"
    )
    assert closed.status_code == 200, closed.text
    closed_vote = await client.post(
        f"/feature-requests/{request_id}/vote", headers=author_headers
    )
    assert closed_vote.status_code == 409

    # A merged source rejects votes and redirects detail to the canonical target.
    source = await _create_request(
        client, author_headers, title="Duplicate feature request source"
    )
    target = await _create_request(
        client, author_headers, title="Canonical feature request target"
    )
    await _vote(client, voter1_headers, source["id"])
    await _vote(client, voter1_headers, target["id"])
    merged = await client.post(
        f"/admin/feature-requests/{source['id']}/merge",
        json={
            "target_request_id": target["id"],
            "expected_version": 1,
            "reason": "Duplicate of canonical request",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert merged.status_code == 200, merged.text
    merged_vote = await client.post(
        f"/feature-requests/{source['id']}/vote", headers=voter2_headers
    )
    assert merged_vote.status_code == 409
    redirected = await client.get(
        f"/feature-requests/{source['id']}", headers=voter1_headers
    )
    assert redirected.status_code == 200
    assert redirected.json()["id"] == target["id"]
    assert redirected.json()["canonical_request_id"] == target["id"]
    assert redirected.json()["requested_id"] == source["id"]
    assert redirected.json()["vote_count"] == 1
    assert redirected.json()["viewer_has_voted"] is True
    assert redirected.json()["merged_into_request_id"] is None
    assert voter1_id not in redirected.text
    # The canonical request returned by the merge redirect remains votable.
    redirected_vote = await _vote(client, voter2_headers, target["id"])
    assert redirected_vote["vote_count"] == 2

    # Vote rate limit route returns 429 when the helper denies.
    from app.api import feature_requests_routes

    async def _deny(*_args, **_kwargs):
        return False

    monkeypatch.setattr(feature_requests_routes, "allow_fixed_window_rate_limit", _deny)
    limited = await client.post(
        f"/feature-requests/{target['id']}/vote", headers=voter2_headers
    )
    assert limited.status_code == 429


async def test_admin_auth_filters_escaped_search_and_pagination(
    client: AsyncClient, db_session: AsyncSession
):
    author_id, author_headers = await _create_user(db_session)
    voter_id, voter_headers = await _create_user(db_session)
    other_id, other_headers = await _create_user(db_session)
    admin_id, admin_headers = await _create_user(db_session, role="admin")
    support_id, support_headers = await _create_user(db_session, role="support")
    tenant_id = await _create_tenant(db_session, author_id, members=[])

    # Admin surface requires an admin role (never support).
    assert (await client.get("/admin/feature-requests")).status_code == 401
    assert (
        await client.get("/admin/feature-requests", headers=other_headers)
    ).status_code == 403
    assert (
        await client.get("/admin/feature-requests", headers=support_headers)
    ).status_code == 403

    plain = await _create_request(client, author_headers, title="Plain alpha feature")
    percent = await _create_request(
        client, author_headers, title="Discount 100% export feature"
    )
    underscore = await _create_request(
        client, author_headers, title="Snake_case export feature"
    )
    tenant_req = await _create_request(
        client,
        author_headers,
        title="Tenant beta feature",
        visibility="tenant",
        tenant_id=tenant_id,
    )
    await _vote(client, voter_headers, plain["id"])
    patched = await _admin_patch(client, admin_headers, percent["id"], 1, status="planned")
    assert patched.status_code == 200

    listing = await client.get("/admin/feature-requests", headers=admin_headers)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["total"] == 4
    assert {item["id"] for item in body["items"]} == {
        plain["id"],
        percent["id"],
        underscore["id"],
        tenant_req["id"],
    }
    for item in body["items"]:
        for internal in (
            "author_user_id",
            "tenant_id",
            "version",
            "vote_count",
            "moderated_by",
            "deleted_at",
            "merged_into_request_id",
            "status",
            "visibility",
        ):
            assert internal in item
    assert "email" not in json.dumps(body)
    assert "test_feature_" not in json.dumps(body)

    for params, expected_ids in (
        ({"status": "planned"}, {percent["id"]}),
        ({"visibility": "tenant"}, {tenant_req["id"]}),
        ({"visibility": "public"}, {plain["id"], percent["id"], underscore["id"]}),
        ({"tenant_id": tenant_id}, {tenant_req["id"]}),
        ({"author_user_id": author_id}, {plain["id"], percent["id"], underscore["id"], tenant_req["id"]}),
        ({"author_user_id": other_id}, set()),
        ({"search": "%"}, {percent["id"]}),
        ({"search": "_"}, {underscore["id"]}),
        ({"search": "beta"}, {tenant_req["id"]}),
        ({"search": "x" * 101}, None),
    ):
        response = await client.get(
            "/admin/feature-requests", params=params, headers=admin_headers
        )
        if expected_ids is None:
            assert response.status_code == 422
        else:
            assert response.status_code == 200, (params, response.text)
            assert {item["id"] for item in response.json()["items"]} == expected_ids, params

    assert (
        await client.get(
            "/admin/feature-requests", params={"status": "bogus"}, headers=admin_headers
        )
    ).status_code == 422
    assert (
        await client.get(
            "/admin/feature-requests", params={"tenant_id": "not-a-uuid"}, headers=admin_headers
        )
    ).status_code == 422

    top = await client.get(
        "/admin/feature-requests", params={"sort": "top"}, headers=admin_headers
    )
    assert top.json()["items"][0]["id"] == plain["id"]
    assert top.json()["items"][0]["vote_count"] == 1
    paged = await client.get(
        "/admin/feature-requests",
        params={"limit": 2, "offset": 0},
        headers=admin_headers,
    )
    assert len(paged.json()["items"]) == 2
    assert paged.json()["has_more"] is True
    assert paged.json()["next_offset"] == 2


async def test_admin_moderation_version_reason_transitions_audit_and_soft_delete(
    client: AsyncClient, db_session: AsyncSession
):
    author_id, author_headers = await _create_user(db_session)
    _, admin_headers = await _create_user(db_session, role="admin")
    tenant_id = await _create_tenant(db_session, author_id, members=[])
    request = await _create_request(
        client,
        author_headers,
        title="Original requested feature title",
        body="Original body text that must never enter the audit log.",
    )
    request_id = request["id"]

    status_changed = await _admin_patch(
        client,
        admin_headers,
        request_id,
        1,
        reason="Triaged by product",
        status="planned",
        confirm=True,
    )
    assert status_changed.status_code == 200, status_changed.text
    status_body = status_changed.json()
    assert status_body["status"] == "planned"
    assert status_body["version"] == 2
    assert status_body["moderated_at"] is not None
    assert status_body["moderated_by"]
    assert status_body["closed_at"] is None

    conflict = await _admin_patch(
        client, admin_headers, request_id, 1, status="in_progress"
    )
    assert conflict.status_code == 409

    missing_reason = await client.patch(
        f"/admin/feature-requests/{request_id}",
        json={"expected_version": 2, "status": "in_progress"},
        headers=admin_headers,
    )
    assert missing_reason.status_code == 422
    short_reason = await _admin_patch(
        client, admin_headers, request_id, 2, reason="x", status="in_progress"
    )
    assert short_reason.status_code == 422
    bad_confirm = await _admin_patch(
        client,
        admin_headers,
        request_id,
        2,
        status="in_progress",
        confirm=False,
    )
    assert bad_confirm.status_code == 422
    extra_field = await client.patch(
        f"/admin/feature-requests/{request_id}",
        json={
            "expected_version": 2,
            "status": "in_progress",
            "reason": "Valid reason text",
            "unknown": True,
        },
        headers=admin_headers,
    )
    assert extra_field.status_code == 422
    invalid_transition = await _admin_patch(
        client, admin_headers, request_id, 2, status="open"
    )
    assert invalid_transition.status_code == 422

    unsafe_content = await _admin_patch(
        client, admin_headers, request_id, 2, title="Email me at bad@example.com"
    )
    assert unsafe_content.status_code == 422

    content_changed = await _admin_patch(
        client,
        admin_headers,
        request_id,
        2,
        reason="Clarifying title and body",
        title="Updated requested feature title",
        body="Updated body text with enough detail for reviewers.",
        confirm=True,
    )
    assert content_changed.status_code == 200, content_changed.text
    assert content_changed.json()["version"] == 3
    assert content_changed.json()["title"] == "Updated requested feature title"
    assert content_changed.json()["body"] == "Updated body text with enough detail for reviewers."

    progress = await _admin_patch(
        client, admin_headers, request_id, 3, status="in_progress"
    )
    assert progress.status_code == 200
    completed = await _admin_patch(
        client, admin_headers, request_id, 4, status="completed"
    )
    assert completed.status_code == 200
    assert completed.json()["status"] == "completed"
    assert completed.json()["closed_at"] is not None
    reopened = await _admin_patch(
        client, admin_headers, request_id, 5, status="open"
    )
    assert reopened.status_code == 200
    assert reopened.json()["status"] == "open"
    assert reopened.json()["closed_at"] is None

    # Visibility and tenant scope validation.
    no_tenant = await _admin_patch(
        client, admin_headers, request_id, 6, visibility="tenant"
    )
    assert no_tenant.status_code == 422
    bad_tenant = await _admin_patch(
        client,
        admin_headers,
        request_id,
        6,
        visibility="tenant",
        tenant_id=str(uuid.uuid4()),
    )
    assert bad_tenant.status_code == 404
    moved = await _admin_patch(
        client,
        admin_headers,
        request_id,
        6,
        visibility="tenant",
        tenant_id=tenant_id,
        confirm=True,
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["visibility"] == "tenant"
    assert moved.json()["tenant_id"] == tenant_id
    public_with_tenant = await _admin_patch(
        client,
        admin_headers,
        request_id,
        7,
        visibility="public",
        tenant_id=tenant_id,
    )
    assert public_with_tenant.status_code == 422
    reverted = await _admin_patch(
        client, admin_headers, request_id, 7, visibility="public"
    )
    assert reverted.status_code == 200
    assert reverted.json()["tenant_id"] is None
    assert reverted.json()["visibility"] == "public"

    # Audit records have distinct actions, reasons, allowlisted snapshots and
    # never contain the raw title/body text.
    audits = (
        await db_session.execute(
            text(
                "SELECT action, reason, before, after, event_metadata "
                "FROM admin_audit_log WHERE target_type = 'feature_request' "
                "AND target_id = :id ORDER BY created_at, id"
            ),
            {"id": request_id},
        )
    ).mappings().all()
    actions = {row["action"] for row in audits}
    assert "admin.feature_request.status" in actions
    assert "admin.feature_request.update" in actions
    assert "admin.feature_request.visibility" in actions
    assert all(row["reason"] for row in audits)
    serialized = json.dumps([dict(row) for row in audits], default=str)
    for raw in (
        "Original requested feature title",
        "Original body text that must never enter the audit log.",
        "Updated requested feature title",
        "Updated body text with enough detail for reviewers.",
    ):
        assert raw not in serialized
    allowed_snapshot_keys = {
        "request_id",
        "status",
        "visibility",
        "tenant_id",
        "author_user_id",
        "merged_into_request_id",
        "version",
        "title_length",
        "title_sha256",
        "body_length",
        "body_sha256",
        "created_at",
        "updated_at",
        "closed_at",
        "moderated_at",
        "moderated_by",
        "deleted_at",
    }
    saw_title_meta = False
    saw_body_meta = False
    for row in audits:
        for state in (row["before"], row["after"]):
            if state is None:
                continue
            assert "title" not in state
            assert "body" not in state
            assert set(state) <= allowed_snapshot_keys
            saw_title_meta = saw_title_meta or "title_length" in state
            saw_body_meta = saw_body_meta or "body_length" in state
            if "body_sha256" in state:
                assert len(state["body_sha256"]) == 64
    assert saw_title_meta and saw_body_meta

    # Soft delete: reason/version required, public disappears, admin can list
    # deleted rows, and a distinct delete audit row is written.
    assert (
        await client.request(
            "DELETE",
            f"/admin/feature-requests/{request_id}",
            json={"expected_version": 8, "reason": "Duplicate cleanup", "confirm": True},
        )
    ).status_code == 401
    stale_delete = await client.request(
        "DELETE",
        f"/admin/feature-requests/{request_id}",
        json={"expected_version": 1, "reason": "Stale version delete", "confirm": True},
        headers=admin_headers,
    )
    assert stale_delete.status_code == 409
    missing_delete_reason = await client.request(
        "DELETE",
        f"/admin/feature-requests/{request_id}",
        json={"expected_version": 8, "confirm": True},
        headers=admin_headers,
    )
    assert missing_delete_reason.status_code == 422
    deleted = await client.request(
        "DELETE",
        f"/admin/feature-requests/{request_id}",
        json={"expected_version": 8, "reason": "Removing duplicate request", "confirm": True},
        headers=admin_headers,
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
    assert deleted.json()["deleted_at"] is not None
    assert deleted.json()["version"] == 9
    assert (await client.get(f"/feature-requests/{request_id}")).status_code == 404
    assert (
        await client.get("/feature-requests", params={"status": "open"})
    ).json()["items"] == []
    default_list = await client.get("/admin/feature-requests", headers=admin_headers)
    assert default_list.json()["items"] == []
    deleted_list = await client.get(
        "/admin/feature-requests",
        params={"include_deleted": "true"},
        headers=admin_headers,
    )
    assert [item["id"] for item in deleted_list.json()["items"]] == [request_id]
    assert deleted_list.json()["items"][0]["deleted_at"] is not None
    post_delete_patch = await _admin_patch(
        client, admin_headers, request_id, 9, title="Should not edit deleted"
    )
    assert post_delete_patch.status_code == 404

    delete_audit = (
        await db_session.execute(
            text(
                "SELECT action, before, after, event_metadata FROM admin_audit_log "
                "WHERE action = 'admin.feature_request.delete' AND target_id = :id"
            ),
            {"id": request_id},
        )
    ).mappings().one()
    assert delete_audit["action"] == "admin.feature_request.delete"
    assert "Updated body text" not in json.dumps(dict(delete_audit), default=str)
    assert delete_audit["event_metadata"]["soft_delete"] is True


async def test_admin_merge_transfers_and_dedupes_votes_bumps_versions_and_audits_counts(
    client: AsyncClient, db_session: AsyncSession
):
    author_id, author_headers = await _create_user(db_session)
    voter1_id, voter1_headers = await _create_user(db_session)
    voter2_id, voter2_headers = await _create_user(db_session)
    voter3_id, voter3_headers = await _create_user(db_session)
    _, admin_headers = await _create_user(db_session, role="admin")

    source = await _create_request(
        client,
        author_headers,
        title="Source duplicate feature request",
        body="Source body text that must not appear in merge audit snapshots.",
    )
    target = await _create_request(
        client,
        author_headers,
        title="Target canonical feature request",
        body="Target body text that must not appear in merge audit snapshots.",
    )
    await _vote(client, voter1_headers, source["id"])
    await _vote(client, voter2_headers, source["id"])
    await _vote(client, voter3_headers, source["id"])
    await _vote(client, voter1_headers, target["id"])
    await _vote(client, voter2_headers, target["id"])

    no_confirm = await client.post(
        f"/admin/feature-requests/{source['id']}/merge",
        json={
            "target_request_id": target["id"],
            "expected_version": 1,
            "reason": "Duplicate merge reason",
        },
        headers=admin_headers,
    )
    assert no_confirm.status_code == 422
    false_confirm = await client.post(
        f"/admin/feature-requests/{source['id']}/merge",
        json={
            "target_request_id": target["id"],
            "expected_version": 1,
            "reason": "Duplicate merge reason",
            "confirm": False,
        },
        headers=admin_headers,
    )
    assert false_confirm.status_code == 422
    stale = await client.post(
        f"/admin/feature-requests/{source['id']}/merge",
        json={
            "target_request_id": target["id"],
            "expected_version": 99,
            "reason": "Duplicate merge reason",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert stale.status_code == 409
    self_merge = await client.post(
        f"/admin/feature-requests/{source['id']}/merge",
        json={
            "target_request_id": source["id"],
            "expected_version": 1,
            "reason": "Self merge must fail",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert self_merge.status_code == 422
    missing_target = await client.post(
        f"/admin/feature-requests/{source['id']}/merge",
        json={
            "target_request_id": str(uuid.uuid4()),
            "expected_version": 1,
            "reason": "Missing target must fail",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert missing_target.status_code == 404

    # Merge target search is scoped to source visibility/tenant across all pages.
    merge_targets = await client.get(
        "/admin/feature-requests/merge-targets",
        params={"source_request_id": source["id"]},
        headers=admin_headers,
    )
    assert merge_targets.status_code == 200, merge_targets.text
    assert [item["id"] for item in merge_targets.json()["items"]] == [target["id"]]
    assert merge_targets.json()["source_visibility"] == "public"
    searched_targets = await client.get(
        "/admin/feature-requests/merge-targets",
        params={"source_request_id": source["id"], "search": "canonical"},
        headers=admin_headers,
    )
    assert [item["id"] for item in searched_targets.json()["items"]] == [target["id"]]

    merged = await client.post(
        f"/admin/feature-requests/{source['id']}/merge",
        json={
            "target_request_id": target["id"],
            "expected_version": 1,
            "reason": "Merging duplicate into canonical request",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert merged.status_code == 200, merged.text
    merged_body = merged.json()
    assert merged_body["id"] == source["id"]
    assert merged_body["status"] == "duplicate"
    assert merged_body["merged_into_request_id"] == target["id"]
    assert merged_body["version"] == 2
    assert merged_body["closed_at"] is not None
    assert merged_body["target_request_id"] == target["id"]
    assert merged_body["transferred_votes"] == 1
    assert merged_body["deduped_votes"] == 2
    assert merged_body["source_vote_count"] == 3
    assert merged_body["target_vote_count"] == 3
    assert merged_body["target"]["version"] == 2
    assert merged_body["target"]["vote_count"] == 3

    source_votes = await db_session.scalar(
        text("SELECT count(*) FROM feature_request_votes WHERE request_id = :rid"),
        {"rid": source["id"]},
    )
    target_votes = await db_session.scalar(
        text("SELECT count(*) FROM feature_request_votes WHERE request_id = :rid"),
        {"rid": target["id"]},
    )
    assert source_votes == 0
    assert target_votes == 3

    # Stored source row reflects duplicate/merged state and bumped versions.
    rows = (
        await db_session.execute(
            text(
                "SELECT id, status, merged_into_request_id, version FROM feature_requests "
                "WHERE id = ANY(:ids)"
            ),
            {"ids": [source["id"], target["id"]]},
        )
    ).mappings().all()
    by_id = {str(row["id"]): row for row in rows}
    assert by_id[source["id"]]["status"] == "duplicate"
    assert str(by_id[source["id"]]["merged_into_request_id"]) == target["id"]
    assert by_id[source["id"]]["version"] == 2
    assert by_id[target["id"]]["version"] == 2

    # Public detail redirects merged source to the canonical target.
    redirected = await client.get(f"/feature-requests/{source['id']}")
    assert redirected.status_code == 200
    assert redirected.json()["id"] == target["id"]
    assert redirected.json()["vote_count"] == 3
    assert redirected.json()["requested_id"] == source["id"]
    assert redirected.json()["canonical_request_id"] == target["id"]

    # Already-merged source/target and cycle-like chains are rejected.
    source_again = await client.post(
        f"/admin/feature-requests/{source['id']}/merge",
        json={
            "target_request_id": target["id"],
            "expected_version": 2,
            "reason": "Already merged source",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert source_again.status_code == 409
    target_again = await client.post(
        f"/admin/feature-requests/{target['id']}/merge",
        json={
            "target_request_id": source["id"],
            "expected_version": 2,
            "reason": "Merged target back-edge would create a cycle",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert target_again.status_code == 422
    fresh_source = await _create_request(
        client, author_headers, title="Fresh source for merged target"
    )
    fresh_target_again = await client.post(
        f"/admin/feature-requests/{fresh_source['id']}/merge",
        json={
            "target_request_id": source["id"],
            "expected_version": 1,
            "reason": "Merged target must reject",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert fresh_target_again.status_code == 409

    # Cross-scope merges are rejected.
    tenant_id = await _create_tenant(db_session, author_id, members=[])
    tenant_source = await _create_request(
        client,
        author_headers,
        title="Tenant source feature request",
        visibility="tenant",
        tenant_id=tenant_id,
    )
    cross_scope = await client.post(
        f"/admin/feature-requests/{tenant_source['id']}/merge",
        json={
            "target_request_id": target["id"],
            "expected_version": 1,
            "reason": "Cross scope merge must fail",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert cross_scope.status_code == 422
    other_tenant_id = await _create_tenant(db_session, author_id, members=[])
    other_tenant_target = await _create_request(
        client,
        author_headers,
        title="Other tenant target feature request",
        visibility="tenant",
        tenant_id=other_tenant_id,
    )
    cross_tenant = await client.post(
        f"/admin/feature-requests/{tenant_source['id']}/merge",
        json={
            "target_request_id": other_tenant_target["id"],
            "expected_version": 1,
            "reason": "Cross tenant merge must fail",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert cross_tenant.status_code == 422
    # Verify another fresh tenant pair and a manual cycle rejection.
    second_source = await _create_request(
        client,
        author_headers,
        title="Another tenant source request",
        visibility="tenant",
        tenant_id=tenant_id,
    )
    mismatch = await client.post(
        f"/admin/feature-requests/{second_source['id']}/merge",
        json={
            "target_request_id": other_tenant_target["id"],
            "expected_version": 1,
            "reason": "Tenant mismatch must reject",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert mismatch.status_code == 422

    cycle_source = await _create_request(
        client, author_headers, title="Cycle source feature request"
    )
    cycle_target = await _create_request(
        client, author_headers, title="Cycle target feature request"
    )
    await db_session.execute(
        text(
            "UPDATE feature_requests SET merged_into_request_id = :target "
            "WHERE id = :source"
        ),
        {"target": cycle_source["id"], "source": cycle_target["id"]},
    )
    await db_session.commit()
    # Cycle-like target is marked merged, so merge must be rejected without
    # creating a loop or modifying versions.
    cycle = await client.post(
        f"/admin/feature-requests/{cycle_source['id']}/merge",
        json={
            "target_request_id": cycle_target["id"],
            "expected_version": 1,
            "reason": "Cycle must reject",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert cycle.status_code == 422

    # Merge audit is distinct, count-only and has no raw text or voter ids.
    audits = (
        await db_session.execute(
            text(
                "SELECT action, before, after, event_metadata FROM admin_audit_log "
                "WHERE action = 'admin.feature_request.merge' AND target_id = :id"
            ),
            {"id": source["id"]},
        )
    ).mappings().all()
    assert len(audits) == 1
    audit = audits[0]
    assert audit["action"] == "admin.feature_request.merge"
    metadata = audit["event_metadata"]
    assert metadata["transferred_votes"] == 1
    assert metadata["deduped_votes"] == 2
    assert metadata["source_vote_count"] == 3
    assert metadata["target_vote_count_after"] == 3
    audit_text = json.dumps(dict(audit), default=str)
    for leaked in (
        "Source body text",
        "Target body text",
        "Source duplicate feature request",
        "Target canonical feature request",
        voter1_id,
        voter2_id,
        voter3_id,
        author_id,
    ):
        assert leaked not in audit_text

    # Merged rows can still be edited for title/body only; scope/status changes
    # remain rejected. Unchanged fields are tolerated.
    merged_title_edit = await _admin_patch(
        client,
        admin_headers,
        source["id"],
        2,
        title="Clarified merged duplicate title",
        reason="Clarify duplicate title",
    )
    assert merged_title_edit.status_code == 200, merged_title_edit.text
    assert merged_title_edit.json()["title"] == "Clarified merged duplicate title"
    assert merged_title_edit.json()["status"] == "duplicate"
    assert merged_title_edit.json()["version"] == 3
    merged_scope_change = await _admin_patch(
        client,
        admin_headers,
        source["id"],
        3,
        status="open",
        reason="Merged row must remain duplicate",
    )
    assert merged_scope_change.status_code == 409
    merged_visibility_unchanged = await _admin_patch(
        client,
        admin_headers,
        source["id"],
        3,
        visibility="public",
        tenant_id=None,
        title="Second merged title clarification",
        reason="Clarify merged title with explicit unchanged scope",
    )
    assert merged_visibility_unchanged.status_code == 200
    assert merged_visibility_unchanged.json()["version"] == 4


async def test_rate_limit_helper_denies_and_fails_open(monkeypatch):
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/feature-requests",
            "headers": [],
            "client": ("203.0.113.7", 12345),
        }
    )

    class FakeRedis:
        def __init__(self, result: int):
            self.result = result
            self.keys: list[str] = []
            self.args: tuple[Any, ...] = ()

        async def eval(self, script, numkeys, *args):
            self.keys = [str(args[0]), str(args[1])]
            self.args = args
            return self.result

    async def _factory(result: int):
        redis = FakeRedis(result)

        async def _get():
            return redis

        return _get, redis

    getter, redis = await _factory(0)
    monkeypatch.setattr(request_rate_limit, "get_redis_cache_client", getter)
    denied = await request_rate_limit.allow_fixed_window_rate_limit(
        request,
        bucket="feature-request-vote",
        user_id="user-secret-id",
        user_limit=1,
        ip_limit=2,
        window_seconds=60,
    )
    assert denied is False
    assert all("user-secret-id" not in key for key in redis.keys)
    assert all("203.0.113.7" not in key for key in redis.keys)
    assert "feature-request-vote" in redis.keys[0]

    getter, _ = await _factory(1)
    monkeypatch.setattr(request_rate_limit, "get_redis_cache_client", getter)
    allowed = await request_rate_limit.allow_fixed_window_rate_limit(
        request,
        bucket="feature-request-vote",
        user_id="user-secret-id",
        user_limit=1,
        ip_limit=2,
        window_seconds=60,
    )
    assert allowed is True

    async def _broken():
        raise RuntimeError("redis down")

    monkeypatch.setattr(request_rate_limit, "get_redis_cache_client", _broken)
    fail_open = await request_rate_limit.allow_fixed_window_rate_limit(
        request,
        bucket="feature-request-vote",
        user_id="user-secret-id",
        user_limit=1,
        ip_limit=2,
        window_seconds=60,
    )
    assert fail_open is True


async def test_gdpr_user_erasure_and_tenant_deletion_keep_board_safe(
    client: AsyncClient, db_session: AsyncSession
):
    author_id, author_headers = await _create_user(db_session)
    voter_id, voter_headers = await _create_user(db_session)
    _, admin_headers = await _create_user(db_session, role="admin")
    tenant_id = await _create_tenant(db_session, author_id, members=[voter_id])
    public = await _create_request(client, author_headers, title="GDPR public feature")
    tenant_request = await _create_request(
        client,
        author_headers,
        title="GDPR tenant feature request",
        visibility="tenant",
        tenant_id=tenant_id,
    )
    await _vote(client, voter_headers, public["id"])
    await _vote(client, author_headers, tenant_request["id"])
    moderated = await _admin_patch(
        client, admin_headers, public["id"], 1, status="planned"
    )
    assert moderated.status_code == 200
    assert "feature_requests_and_votes" in gdpr_service.public_policy()["export_scope"][
        "included"
    ]

    # GDPR deletion steps cover vote removal and attribution nulling.
    steps = {step.key: step for step in gdpr_service.DELETION_STEPS}
    for key in (
        "feature_request_votes",
        "feature_request_author",
        "feature_request_moderator",
    ):
        assert key in steps
    for key in ("feature_request_votes", "feature_request_author"):
        step = steps[key]
        await db_session.execute(text(step.sql), {"uid": voter_id})
    # Voter's attribution step only touches rows authored by voter; delete the
    # author attribution explicitly as the workflow would do for author_id.
    await db_session.execute(text(steps["feature_request_author"].sql), {"uid": author_id})
    await db_session.commit()
    vote_rows = await db_session.scalar(
        text("SELECT count(*) FROM feature_request_votes WHERE user_id = :uid"),
        {"uid": voter_id},
    )
    assert vote_rows == 0
    author_rows = await db_session.scalar(
        text("SELECT count(*) FROM feature_requests WHERE author_user_id = :uid"),
        {"uid": author_id},
    )
    assert author_rows == 0
    preserved = (
        await db_session.execute(
            text("SELECT title, body, author_user_id FROM feature_requests WHERE id = :id"),
            {"id": public["id"]},
        )
    ).mappings().one()
    assert preserved["title"] == "GDPR public feature"
    assert preserved["author_user_id"] is None

    # Deleting a user directly also SET NULLs authorship and cascades votes.
    await db_session.execute(text("DELETE FROM session WHERE \"userId\" = :uid"), {"uid": voter_id})
    await db_session.execute(text("DELETE FROM tenant_members WHERE user_id = :uid"), {"uid": voter_id})
    await db_session.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": voter_id})
    await db_session.commit()
    assert (
        await db_session.scalar(
            text("SELECT count(*) FROM feature_request_votes WHERE user_id = :uid"),
            {"uid": voter_id},
        )
    ) == 0

    # Tenant deletion soft-deletes tenant-scoped requests and keeps the
    # visibility/tenant check constraint valid.
    await db_session.execute(
        text("DELETE FROM tenant_members WHERE tenant_id = :tid"), {"tid": tenant_id}
    )
    await db_session.execute(
        text("DELETE FROM tenants WHERE id = :tid"), {"tid": tenant_id}
    )
    await db_session.commit()
    tenant_row = (
        await db_session.execute(
            text(
                "SELECT visibility, tenant_id, deleted_at, version "
                "FROM feature_requests WHERE id = :id"
            ),
            {"id": tenant_request["id"]},
        )
    ).mappings().one()
    assert tenant_row["visibility"] == "public"
    assert tenant_row["tenant_id"] is None
    assert tenant_row["deleted_at"] is not None
    assert tenant_row["version"] == 2
    assert (await client.get(f"/feature-requests/{tenant_request['id']}")).status_code == 404
    admin_deleted = await client.get(
        "/admin/feature-requests",
        params={"include_deleted": "true"},
        headers=admin_headers,
    )
    assert tenant_request["id"] in {item["id"] for item in admin_deleted.json()["items"]}


async def test_admin_soft_delete_accepts_query_parameters_and_version_alias(
    client: AsyncClient, db_session: AsyncSession
):
    _, author_headers = await _create_user(db_session)
    _, admin_headers = await _create_user(db_session, role="admin")
    first = await _create_request(client, author_headers, title="Query delete feature")
    query_delete = await client.request(
        "DELETE",
        f"/admin/feature-requests/{first['id']}",
        params={"version": 1, "confirm": "true", "reason": "Query parameter delete"},
        headers=admin_headers,
    )
    assert query_delete.status_code == 200, query_delete.text
    assert query_delete.json()["deleted"] is True

    second = await _create_request(client, author_headers, title="Version alias feature")
    alias_delete = await client.request(
        "DELETE",
        f"/admin/feature-requests/{second['id']}",
        json={"version": 1, "confirm": True, "reason": "Version alias delete"},
        headers=admin_headers,
    )
    assert alias_delete.status_code == 200, alias_delete.text
    assert alias_delete.json()["deleted"] is True


def test_migration_0120_shape_is_additive_reversible_and_chained():
    path = Path(__file__).parents[1] / "alembic/versions/0120_feature_voting.py"
    spec = importlib.util.spec_from_file_location("feature_voting_migration", path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.revision == "0120_feature_voting"
    assert migration.down_revision == "0119_product_feedback"

    calls: list[tuple[str, Any]] = []
    tables: dict[str, set[str]] = {}
    constraints: dict[str, set[str]] = {}

    class FakeOp:
        def create_table(self, name, *args, **kwargs):
            calls.append(("create_table", name))
            columns: set[str] = set()
            table_constraints: set[str] = set()
            for item in args:
                if hasattr(item, "name") and item.__class__.__name__ == "Column":
                    columns.add(str(item.name))
                elif hasattr(item, "name"):
                    table_constraints.add(str(item.name))
            tables[name] = columns
            constraints[name] = table_constraints

        def create_index(self, name, table, *args, **kwargs):
            calls.append(("create_index", f"{table}.{name}"))

        def drop_index(self, name, *, table_name):
            calls.append(("drop_index", f"{table_name}.{name}"))

        def drop_table(self, name):
            calls.append(("drop_table", name))

        def execute(self, sql, *args, **kwargs):
            calls.append(("execute", " ".join(str(sql).split())))

    migration.op = FakeOp()
    migration.upgrade()
    assert calls[:2] == [
        ("create_table", "feature_requests"),
        ("create_index", "feature_requests.idx_feature_requests_visibility_status_created"),
    ]
    assert ("create_table", "feature_request_votes") in calls
    assert (
        "create_index",
        "feature_request_votes.uq_feature_request_votes_request_user"
        if False
        else "feature_request_votes.idx_feature_request_votes_request_created",
    ) in calls
    assert tables["feature_requests"] == {
        "id",
        "title",
        "body",
        "author_user_id",
        "visibility",
        "tenant_id",
        "status",
        "merged_into_request_id",
        "version",
        "created_at",
        "updated_at",
        "closed_at",
        "moderated_at",
        "moderated_by",
        "deleted_at",
    }
    assert tables["feature_request_votes"] == {"id", "request_id", "user_id", "created_at"}
    assert constraints["feature_requests"] >= {
        "ck_feature_requests_title",
        "ck_feature_requests_body",
        "ck_feature_requests_visibility",
        "ck_feature_requests_visibility_tenant",
        "ck_feature_requests_status",
        "ck_feature_requests_merge_not_self",
        "ck_feature_requests_version",
    }
    assert any(
        call[0] == "execute" and "feature_requests_tenant_soften" in call[1]
        for call in calls
    )
    index_names = {call[1] for call in calls if call[0] == "create_index"}
    assert {
        "feature_requests.idx_feature_requests_visibility_status_created",
        "feature_requests.idx_feature_requests_tenant_status_created",
        "feature_requests.idx_feature_requests_author_created",
        "feature_requests.idx_feature_requests_merged_into",
        "feature_request_votes.idx_feature_request_votes_request_created",
        "feature_request_votes.idx_feature_request_votes_user_created",
    } <= index_names

    calls.clear()
    migration.downgrade()
    assert calls[0][0] == "execute"
    assert ("drop_table", "feature_request_votes") in calls
    assert calls[-1] == ("drop_table", "feature_requests")

    source = path.read_text(encoding="utf-8")
    assert "UniqueConstraint" in source
    assert "uq_feature_request_votes_request_user" in source
    assert "ondelete=\"CASCADE\"" in source
    assert "ondelete=\"SET NULL\"" in source
