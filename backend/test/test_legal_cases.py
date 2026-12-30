"""Counsel-only legal cases, scoped holds, case exports and role isolation (#2142)."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.database import models
from app.services import admin_export_service, gdpr_service, legal_service
from app.services.gdpr_service import canonical_export_bytes


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
    verified: bool = True,
    email: str | None = None,
) -> tuple[str, str]:
    user_id = str(uuid.uuid4())
    address = email or f"legal_{user_id.replace('-', '')}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, :name, :role, :verified, 'free', 'active', false)"
        ),
        {
            "id": user_id,
            "email": address,
            "name": f"Legal Fixture {role}",
            "role": role,
            "verified": verified,
        },
    )
    await db.commit()
    return user_id, address


async def _headers(
    db: AsyncSession,
    user_id: str,
    *,
    token_override: str | None = None,
) -> dict[str, str]:
    token = token_override or f"test_sess_legal_{uuid.uuid4().hex}"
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


async def _legal_actor(db: AsyncSession) -> tuple[str, dict[str, str]]:
    user_id, _ = await _create_user(db, role="legal")
    return user_id, await _headers(db, user_id)


async def _admin_actor(db: AsyncSession) -> tuple[str, dict[str, str]]:
    user_id, _ = await _create_user(db, role="admin")
    return user_id, await _headers(db, user_id)


def _detail_code(response) -> str | None:
    body = response.json()
    detail = body.get("detail")
    if isinstance(detail, dict):
        if "code" in detail:
            return str(detail["code"])
        nested = detail.get("error")
        if isinstance(nested, dict) and "code" in nested:
            return str(nested["code"])
    error = body.get("error")
    if isinstance(error, dict) and "code" in error:
        return str(error["code"])
    return None


async def _create_case(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    number: str | None = None,
) -> dict[str, Any]:
    response = await client.post(
        "/legal/cases",
        json={
            "case_number": number or f"LIT-{uuid.uuid4().hex[:10]}",
            "title": "Fixture legal matter",
            "description": "Counsel fixture case",
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _seed_subject(db: AsyncSession) -> tuple[str, str, str, str]:
    user_id, email = await _create_user(db)
    resume_id = str(uuid.uuid4())
    payment_id = str(uuid.uuid4())
    db.add(
        models.Resume(
            id=resume_id,
            user_id=user_id,
            title="Legal Export Resume",
            latex_content="\\documentclass{article}\\begin{document}Legal resume\\end{document}",
            structured_content={"summary": "candidate", "api_token": "resume-secret-token"},
            resume_settings={"theme": "serif", "github_token": "resume-settings-secret"},
        )
    )
    db.add(
        models.Payment(
            id=payment_id,
            user_id=user_id,
            provider="dodo",
            provider_payment_id=f"pay_{uuid.uuid4().hex[:12]}",
            amount=19900,
            currency="INR",
            status="paid",
        )
    )
    db.add(
        models.UserAPIKey(
            id=str(uuid.uuid4()),
            user_id=user_id,
            provider="openai",
            encrypted_key="encrypted-byok-secret-value",
            key_name="fixture",
        )
    )
    await db.execute(
        text(
            "UPDATE users SET github_access_token = :token, "
            "user_metadata = CAST(:metadata AS jsonb) WHERE id = :uid"
        ),
        {
            "token": "github-secret-access-token",
            "metadata": '{"zotero_token": "zotero-secret-token", "theme": "dark"}',
            "uid": user_id,
        },
    )
    await db.execute(
        text(
            'INSERT INTO "twoFactor" (id, "userId", secret, "backupCodes") '
            "VALUES (:id, :uid, :secret, :backup)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "secret": "ab" * 32,
            "backup": "cd" * 32,
        },
    )
    await db.commit()
    return user_id, email, resume_id, payment_id


# --------------------------------------------------------------------------- #
#  Auth matrix / removed admin routes                                          #
# --------------------------------------------------------------------------- #


async def test_legal_auth_matrix_and_removed_admin_routes(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    assert (await client.get("/legal/cases")).status_code == 401

    user_id, _ = await _create_user(db_session)
    user_headers = await _headers(db_session, user_id)
    assert (await client.get("/legal/cases", headers=user_headers)).status_code == 403

    support_id, _ = await _create_user(db_session, role="support")
    support_headers = await _headers(db_session, support_id)
    assert (await client.get("/legal/cases", headers=support_headers)).status_code == 403

    admin_id, admin_headers = await _admin_actor(db_session)
    assert (await client.get("/legal/cases", headers=admin_headers)).status_code == 403

    unverified_legal, _ = await _create_user(db_session, role="legal", verified=False)
    unverified_headers = await _headers(db_session, unverified_legal)
    assert (await client.get("/legal/cases", headers=unverified_headers)).status_code == 403

    legal_id, legal_headers = await _legal_actor(db_session)
    listed = await client.get("/legal/cases", headers=legal_headers)
    assert listed.status_code == 200, listed.text

    # Legal cannot pass admin gates even when its email matches ADMIN_EMAIL.
    legal_email = await db_session.scalar(
        text("SELECT email FROM users WHERE id = :uid"), {"uid": legal_id}
    )
    monkeypatch.setattr(settings, "ADMIN_EMAIL", legal_email, raising=False)
    assert (await client.get("/admin/audit", headers=legal_headers)).status_code == 403
    monkeypatch.setattr(settings, "ADMIN_EMAIL", "", raising=False)

    # Old admin hold routes are gone; admin GDPR review stays admin-only.
    for method, path in (
        ("GET", "/admin/gdpr/legal-holds"),
        ("POST", "/admin/gdpr/legal-holds"),
        ("POST", "/admin/gdpr/legal-holds/00000000-0000-0000-0000-000000000000/release"),
    ):
        response = await client.request(method, path, headers=admin_headers, json={})
        assert response.status_code in {404, 405}, response.text
    assert (await client.get("/admin/gdpr/requests", headers=legal_headers)).status_code == 403


def test_require_legal_actor_rejects_legacy_jwt_and_returns_503_on_db_failure():
    import asyncio
    from types import SimpleNamespace

    from fastapi import HTTPException
    from fastapi.security import HTTPAuthorizationCredentials
    from starlette.requests import Request

    from app.middleware.auth_middleware import require_legal_actor

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/legal/cases",
            "headers": [(b"authorization", b"Bearer some-legacy-token")],
        }
    )
    credentials = HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="some-legacy-token"
    )

    class BrokenDB:
        async def execute(self, *args, **kwargs):
            raise RuntimeError("database unavailable")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(require_legal_actor(request, credentials, BrokenDB()))
    assert exc.value.status_code == 503

    request_no_token = Request(
        {"type": "http", "method": "GET", "path": "/legal/cases", "headers": []}
    )
    with pytest.raises(HTTPException) as exc2:
        asyncio.run(require_legal_actor(request_no_token, None, SimpleNamespace()))
    assert exc2.value.status_code == 401


# --------------------------------------------------------------------------- #
#  Cases, holds, scopes                                                        #
# --------------------------------------------------------------------------- #


async def test_case_and_scoped_holds_validation_and_multi_case(
    client: AsyncClient, db_session: AsyncSession
):
    _legal_id, legal_headers = await _legal_actor(db_session)
    subject_id, _email, resume_id, payment_id = await _seed_subject(db_session)

    case = await _create_case(client, legal_headers)
    assert case["immutable"] is True
    assert case["case_number"].startswith("LIT-")

    duplicate_case = await client.post(
        "/legal/cases",
        json={"case_number": case["case_number"], "title": "Duplicate"},
        headers=legal_headers,
    )
    assert duplicate_case.status_code == 409
    assert duplicate_case.json()["detail"]["code"] == "case_exists"

    # Invalid/missing/anonymized scopes.
    missing = await client.post(
        f"/legal/cases/{case['id']}/holds",
        json={
            "scope_type": "user",
            "scope_id": str(uuid.uuid4()),
            "reason": "Missing subject hold",
        },
        headers=legal_headers,
    )
    assert missing.status_code == 404

    anonymized_id, _ = await _create_user(db_session)
    await db_session.execute(
        text("UPDATE users SET email = :email WHERE id = :uid"),
        {"email": f"deleted+{uuid.uuid4().hex[:10]}@privacy.invalid", "uid": anonymized_id},
    )
    await db_session.commit()
    anonymized = await client.post(
        f"/legal/cases/{case['id']}/holds",
        json={
            "scope_type": "user",
            "scope_id": anonymized_id,
            "reason": "Anonymized subject hold",
        },
        headers=legal_headers,
    )
    assert anonymized.status_code == 409
    assert anonymized.json()["detail"]["code"] == "account_anonymized"

    user_hold = await client.post(
        f"/legal/cases/{case['id']}/holds",
        json={
            "scope_type": "user",
            "scope_id": subject_id,
            "reason": "Litigation hold for subject",
        },
        headers=legal_headers,
    )
    assert user_hold.status_code == 201, user_hold.text
    hold = user_hold.json()
    assert hold["user_id"] == subject_id
    assert hold["scope_type"] == "user"
    assert hold["scope_id"] == subject_id

    duplicate_hold = await client.post(
        f"/legal/cases/{case['id']}/holds",
        json={
            "scope_type": "user",
            "scope_id": subject_id,
            "reason": "Duplicate active hold",
        },
        headers=legal_headers,
    )
    assert duplicate_hold.status_code == 409
    assert duplicate_hold.json()["detail"]["code"] == "hold_exists"

    resume_hold = await client.post(
        f"/legal/cases/{case['id']}/holds",
        json={
            "scope_type": "resume",
            "scope_id": resume_id,
            "reason": "Resume evidence hold",
        },
        headers=legal_headers,
    )
    assert resume_hold.status_code == 201, resume_hold.text
    assert resume_hold.json()["user_id"] == subject_id

    payment_hold = await client.post(
        f"/legal/cases/{case['id']}/holds",
        json={
            "scope_type": "payment",
            "scope_id": payment_id,
            "reason": "Payment dispute hold",
        },
        headers=legal_headers,
    )
    assert payment_hold.status_code == 201, payment_hold.text
    assert payment_hold.json()["user_id"] == subject_id

    # Same scope may be held by a different case.
    second_case = await _create_case(client, legal_headers)
    second_hold = await client.post(
        f"/legal/cases/{second_case['id']}/holds",
        json={
            "scope_type": "user",
            "scope_id": subject_id,
            "reason": "Second case holds same subject",
        },
        headers=legal_headers,
    )
    assert second_hold.status_code == 201, second_hold.text

    detail = await client.get(f"/legal/cases/{case['id']}", headers=legal_headers)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert len(body["active_holds"]) == 3
    assert len(body["holds"]) == 3

    released = await client.post(
        f"/legal/holds/{hold['id']}/release",
        json={"reason": "Counsel released user hold"},
        headers=legal_headers,
    )
    assert released.status_code == 200, released.text
    assert released.json()["active"] is False
    assert released.json()["release_reason"] == "Counsel released user hold"

    second_release = await client.post(
        f"/legal/holds/{hold['id']}/release",
        json={"reason": "Release again"},
        headers=legal_headers,
    )
    assert second_release.status_code == 404


# --------------------------------------------------------------------------- #
#  Role assignment approvals / last legal / access review                     #
# --------------------------------------------------------------------------- #


async def test_role_approvals_self_approval_and_last_legal_guard(
    client: AsyncClient, db_session: AsyncSession
):
    admin1_id, admin1_headers = await _admin_actor(db_session)
    admin2_id, admin2_headers = await _admin_actor(db_session)
    target_id, target_email = await _create_user(db_session)

    # Legal grant without approval is rejected.
    missing = await client.patch(
        f"/admin/users/{target_id}/role",
        json={"role": "legal", "reason": "Counsel needs access"},
        headers=admin1_headers,
    )
    assert missing.status_code == 409
    assert _detail_code(missing) == "approval_required"

    created = await client.post(
        "/admin/approvals",
        json={
            "request_type": "role_escalation",
            "payload": {
                "target_user_id": target_id,
                "previous_role": "user",
                "new_role": "legal",
            },
            "reason": "Grant verified legal counsel role",
            "expires_in_hours": 24,
        },
        headers=admin1_headers,
    )
    assert created.status_code == 201, created.text
    approval_id = created.json()["id"]

    self_approval = await client.post(
        f"/admin/approvals/{approval_id}/approve",
        json={"note": "Approving my own request"},
        headers=admin1_headers,
    )
    assert self_approval.status_code == 409
    assert _detail_code(self_approval) == "approval_self_review"

    approved = await client.post(
        f"/admin/approvals/{approval_id}/approve",
        json={"note": "Second admin confirms counsel identity"},
        headers=admin2_headers,
    )
    assert approved.status_code == 200, approved.text

    promoted = await client.patch(
        f"/admin/users/{target_id}/role",
        json={
            "role": "legal",
            "reason": "Granted with second-admin approval",
            "approval_id": approval_id,
        },
        headers=admin1_headers,
    )
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["role"] == "legal"

    # admin -> legal also requires approval.
    admin_target_id, _ = await _create_user(db_session, role="admin")
    missing_admin_to_legal = await client.patch(
        f"/admin/users/{admin_target_id}/role",
        json={"role": "legal", "reason": "Move admin to legal"},
        headers=admin1_headers,
    )
    assert missing_admin_to_legal.status_code == 409
    assert _detail_code(missing_admin_to_legal) == "approval_required"

    # legal -> user direct demotion is audited, unless it is the last legal
    # account with active holds.
    case = await _create_case(client, await _headers(db_session, target_id))
    subject_id, _ = await _create_user(db_session)
    hold = await client.post(
        f"/legal/cases/{case['id']}/holds",
        json={"scope_type": "user", "scope_id": subject_id, "reason": "Active hold"},
        headers=await _headers(db_session, target_id),
    )
    assert hold.status_code == 201, hold.text

    # target is not the only legal account (admin1/admin2 not legal), but any
    # other legal account avoids the last-legal guard; create one to prove the
    # direct demotion path first.
    other_legal_id, _ = await _create_user(db_session, role="legal")
    demoted = await client.patch(
        f"/admin/users/{other_legal_id}/role",
        json={"role": "support", "reason": "Counsel rotation complete"},
        headers=admin1_headers,
    )
    assert demoted.status_code == 200, demoted.text
    assert demoted.json()["role"] == "support"
    audit_row = await db_session.scalar(
        text(
            'SELECT "after" FROM admin_audit_log '
            "WHERE action = 'user.role.change' AND target_id = :tid "
            "AND \"after\"->>'role' = 'support' ORDER BY created_at DESC LIMIT 1"
        ),
        {"tid": other_legal_id},
    )
    assert audit_row == {"role": "support"}

    # Isolate the "last legal" precondition from any committed rows left by
    # earlier local runs in a shared test database.
    await db_session.execute(
        text("UPDATE users SET role = 'user' WHERE role = 'legal' AND id <> :tid"),
        {"tid": target_id},
    )
    # Legal hold rows are retained for audit and cannot be deleted, so release
    # any active holds committed by earlier cases in the same shared test DB.
    await db_session.execute(
        text(
            "UPDATE gdpr_legal_holds SET active = false, released_at = now(), "
            "released_by = 'test-cleanup', released_email = 'test-cleanup@example.com', "
            "release_reason = 'Test isolation' WHERE active AND id <> :hold_id"
        ),
        {"hold_id": hold.json()["id"]},
    )
    await db_session.commit()
    last_legal = await client.patch(
        f"/admin/users/{target_id}/role",
        json={"role": "user", "reason": "Demote last legal"},
        headers=admin1_headers,
    )
    assert last_legal.status_code == 409
    assert _detail_code(last_legal) == "last_legal"

    # Release the only active hold, then direct demotion succeeds.
    released = await client.post(
        f"/legal/holds/{hold.json()['id']}/release",
        json={"reason": "Hold released for rotation"},
        headers=await _headers(db_session, target_id),
    )
    assert released.status_code == 200, released.text
    demoted_last = await client.patch(
        f"/admin/users/{target_id}/role",
        json={"role": "user", "reason": "No active holds remain"},
        headers=admin1_headers,
    )
    assert demoted_last.status_code == 200, demoted_last.text
    assert demoted_last.json()["role"] == "user"


async def test_access_review_includes_legal_roster_and_flags(
    client: AsyncClient, db_session: AsyncSession
):
    _admin_id, admin_headers = await _admin_actor(db_session)
    legal_id, _ = await _create_user(db_session, role="legal")
    response = await client.get("/admin/access-review", headers=admin_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    accounts = {account["user_id"]: account for account in body["accounts"]}
    assert accounts[legal_id]["role"] == "legal"
    assert accounts[legal_id]["missing_two_factor"] is True
    assert body["summary"]["legal"] >= 1
    assert body["summary"]["legal_without_2fa"] >= 1
    flag_codes = {flag["code"] for flag in body["flags"]}
    assert {"legal_without_2fa", "stale_legal", "never_used_legal"} <= flag_codes


# --------------------------------------------------------------------------- #
#  Export issuance / HMAC / SHA / custody / single-use / tamper / expiry etc. #
# --------------------------------------------------------------------------- #


async def _issue_export(
    client: AsyncClient,
    legal_headers: dict[str, str],
    case_id: str,
    *,
    reason: str = "Counsel production request",
) -> dict[str, Any]:
    response = await client.post(
        f"/legal/cases/{case_id}/exports",
        json={"reason": reason},
        headers=legal_headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_export_requires_signing_key_and_active_hold(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    _legal_id, legal_headers = await _legal_actor(db_session)
    case = await _create_case(client, legal_headers)
    subject_id, _ = await _create_user(db_session)

    no_holds = await client.post(
        f"/legal/cases/{case['id']}/exports",
        json={"reason": "No holds yet"},
        headers=legal_headers,
    )
    assert no_holds.status_code == 409
    assert no_holds.json()["detail"]["code"] == "no_active_holds"

    hold = await client.post(
        f"/legal/cases/{case['id']}/holds",
        json={"scope_type": "user", "scope_id": subject_id, "reason": "Hold for export"},
        headers=legal_headers,
    )
    assert hold.status_code == 201, hold.text

    monkeypatch.setattr(settings, "LEGAL_EXPORT_SIGNING_KEY", "")
    unavailable = await client.post(
        f"/legal/cases/{case['id']}/exports",
        json={"reason": "Key missing export"},
        headers=legal_headers,
    )
    assert unavailable.status_code == 503
    assert unavailable.json()["detail"]["code"] == "legal_export_signing_unavailable"


async def test_export_download_hmac_sha_custody_single_use_and_secret_exclusion(
    client: AsyncClient, db_session: AsyncSession
):
    _legal_id, legal_headers = await _legal_actor(db_session)
    subject_id, subject_email, resume_id, payment_id = await _seed_subject(db_session)
    # Add a binary PDF import row: metadata only, never bytes.
    db_session.add(
        models.ResumePdfImport(
            id=str(uuid.uuid4()),
            user_id=subject_id,
            resume_id=None,
            filename="original.pdf",
            source_sha256="e" * 64,
            size_bytes=len(b"%PDF-1.4 secret binary payload"),
            original_pdf=b"%PDF-1.4 secret binary payload",
            structured_seed={},
            extraction_status="pending",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
    )
    await db_session.commit()

    case = await _create_case(client, legal_headers)
    for scope_type, scope_id, reason in (
        ("user", subject_id, "Subject hold"),
        ("resume", resume_id, "Resume hold"),
        ("payment", payment_id, "Payment hold"),
    ):
        placed = await client.post(
            f"/legal/cases/{case['id']}/holds",
            json={"scope_type": scope_type, "scope_id": scope_id, "reason": reason},
            headers=legal_headers,
        )
        assert placed.status_code == 201, placed.text

    issued = await _issue_export(client, legal_headers, case["id"])
    assert issued["download_token_header"] == "X-Legal-Export-Token"
    assert issued["download_path"].startswith("/legal/case-exports/")
    assert issued["expires_at"]
    token = issued["download_token"]
    export_id = issued["export"]["id"]
    assert issued["export"]["status"] == "ready"
    assert "token_hash" not in issued["export"]
    assert len(issued["export"]["scope_snapshot"]) == 3

    stored = (
        await db_session.execute(
            select(models.LegalCaseExport).where(models.LegalCaseExport.id == export_id)
        )
    ).scalar_one()
    await db_session.refresh(stored)
    assert stored.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert stored.token_hash != token
    assert stored.payload_sha256 is None and stored.bundle_sha256 is None

    # Token is never accepted from query/path; header is required.
    no_header = await client.get(
        f"/legal/case-exports/{export_id}/download?token={token}",
        headers=legal_headers,
    )
    assert no_header.status_code == 400
    assert no_header.json()["detail"]["code"] == "missing_export_token"

    wrong_token = await client.get(
        f"/legal/case-exports/{export_id}/download",
        headers={**legal_headers, "X-Legal-Export-Token": "x" * 64},
    )
    assert wrong_token.status_code == 403
    assert wrong_token.json()["detail"]["code"] == "invalid_export_token"

    # Tampered token body is rejected without consuming the export.
    tampered = token.split(".", 1)[0][:-2] + "AA." + token.split(".", 1)[1]
    tamper_resp = await client.get(
        f"/legal/case-exports/{export_id}/download",
        headers={**legal_headers, "X-Legal-Export-Token": tampered},
    )
    assert tamper_resp.status_code == 403
    assert tamper_resp.json()["detail"]["code"] == "invalid_export_token"

    # Wrong legal actor is rejected by actor binding.
    _other_legal_id, other_headers = await _legal_actor(db_session)
    wrong_actor = await client.get(
        f"/legal/case-exports/{export_id}/download",
        headers={**other_headers, "X-Legal-Export-Token": token},
    )
    assert wrong_actor.status_code == 403
    assert wrong_actor.json()["detail"]["code"] == "invalid_export_token"

    downloaded = await client.get(
        f"/legal/case-exports/{export_id}/download",
        headers={**legal_headers, "X-Legal-Export-Token": token},
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.headers["cache-control"] == "no-store"
    assert downloaded.headers["x-content-type-options"] == "nosniff"
    body = downloaded.json()
    manifest = body["manifest"]
    payload = body["payload"]
    assert manifest["case_id"] == case["id"]
    assert manifest["export_id"] == export_id
    assert payload["case"]["case_number"] == case["case_number"]
    assert len(payload["holds"]) == 3
    assert len(payload["scope_snapshot"]) == 3
    assert len(payload["subject_data"]) == 3
    assert any(entry["action"] == "legal.case.created" for entry in payload["chain_of_custody"])
    assert any(entry["action"] == "legal.hold.placed" for entry in payload["chain_of_custody"])
    assert any(entry["action"] == "legal.export.created" for entry in payload["chain_of_custody"])

    canonical_payload = canonical_export_bytes(payload)
    expected_payload_sha = hashlib.sha256(canonical_payload).hexdigest()
    expected_sig = hmac.new(
        settings.LEGAL_EXPORT_SIGNING_KEY.encode(),
        b"latexy.legal.export.payload.v1\0" + canonical_payload,
        hashlib.sha256,
    ).hexdigest()
    assert manifest["payload_sha256"] == expected_payload_sha
    assert manifest["payload_signature"] == expected_sig
    bundle_sha = hashlib.sha256(downloaded.content).hexdigest()
    assert downloaded.headers["X-Legal-Export-SHA256"] == bundle_sha
    assert downloaded.headers["X-Legal-Export-Payload-SHA256"] == expected_payload_sha

    await db_session.refresh(stored)
    assert stored.status == "downloaded"
    assert stored.token_hash is None
    assert stored.payload_sha256 == expected_payload_sha
    assert stored.bundle_sha256 == bundle_sha
    assert stored.size_bytes == len(downloaded.content)
    assert stored.downloaded_at is not None
    assert stored.row_counts
    # Raw token/bundle bytes are not stored anywhere on the row.
    stored_values = json.dumps(
        {
            "token_hash": stored.token_hash,
            "payload_sha256": stored.payload_sha256,
            "bundle_sha256": stored.bundle_sha256,
            "scope_snapshot": stored.scope_snapshot,
            "row_counts": stored.row_counts,
        },
        default=str,
    )
    assert token not in stored_values

    # Secret values and binary PDF bytes never appear in the bundle.
    text_body = downloaded.text
    for forbidden in (
        "encrypted-byok-secret-value",
        "github-secret-access-token",
        "zotero-secret-token",
        "resume-secret-token",
        "resume-settings-secret",
        "secret binary payload",
    ):
        assert forbidden not in text_body
    assert payload["subject_data"]
    user_scope = next(
        item for item in payload["subject_data"] if item["scope_type"] == "user"
    )
    assert user_scope["data"]["profile"]["email"] == subject_email
    assert user_scope["data"]["resumes"][0]["structured_content"].get("api_token") is None
    assert user_scope["data"]["credentials"]["byok_keys"]

    # Single-use: second download is refused.
    second = await client.get(
        f"/legal/case-exports/{export_id}/download",
        headers={**legal_headers, "X-Legal-Export-Token": token},
    )
    assert second.status_code == 410
    assert second.json()["detail"]["code"] == "export_already_downloaded"

    # Download audited; admin audit surfaces hide all legal.* / legal targets.
    legal_audit_count = await db_session.scalar(
        text("SELECT count(*) FROM admin_audit_log WHERE action LIKE 'legal.%'")
    )
    assert legal_audit_count and legal_audit_count >= 5
    _admin_id, admin_headers = await _admin_actor(db_session)
    audit_response = await client.get("/admin/audit?limit=200", headers=admin_headers)
    assert audit_response.status_code == 200, audit_response.text
    for item in audit_response.json()["items"]:
        assert not item["action"].startswith("legal.")
        assert item["target_type"] not in {"legal_case", "legal_hold", "legal_case_export"}
    export_spec = admin_export_service.normalize_spec(
        report="audit", filters={"action": "legal.case.created"}
    )
    prepared = await admin_export_service.prepare_report(db_session, export_spec)
    assert prepared.row_count == 0


async def test_export_revoke_expiry_caps_and_failed_audit(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    _legal_id, legal_headers = await _legal_actor(db_session)
    subject_id, _ = await _create_user(db_session)
    case = await _create_case(client, legal_headers)
    placed = await client.post(
        f"/legal/cases/{case['id']}/holds",
        json={"scope_type": "user", "scope_id": subject_id, "reason": "Hold for expiry"},
        headers=legal_headers,
    )
    assert placed.status_code == 201, placed.text

    revoked_issue = await _issue_export(client, legal_headers, case["id"])
    revoked_id = revoked_issue["export"]["id"]
    revoked = await client.post(
        f"/legal/case-exports/{revoked_id}/revoke",
        json={"reason": "Privilege correction"},
        headers=legal_headers,
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["status"] == "revoked"
    assert revoked.json()["revoked_at"] is not None
    revoked_download = await client.get(
        f"/legal/case-exports/{revoked_id}/download",
        headers={**legal_headers, "X-Legal-Export-Token": revoked_issue["download_token"]},
    )
    assert revoked_download.status_code == 410
    assert revoked_download.json()["detail"]["code"] == "export_revoked"
    revoke_again = await client.post(
        f"/legal/case-exports/{revoked_id}/revoke",
        json={"reason": "Second revoke"},
        headers=legal_headers,
    )
    assert revoke_again.status_code == 409

    expired_issue = await _issue_export(client, legal_headers, case["id"])
    expired_id = expired_issue["export"]["id"]
    await db_session.execute(
        text(
            "UPDATE legal_case_exports SET created_at = now() - interval '2 hours', "
            "expires_at = now() - interval '1 hour' WHERE id = :id"
        ),
        {"id": expired_id},
    )
    await db_session.commit()
    expired_download = await client.get(
        f"/legal/case-exports/{expired_id}/download",
        headers={**legal_headers, "X-Legal-Export-Token": expired_issue["download_token"]},
    )
    assert expired_download.status_code == 410
    assert expired_download.json()["detail"]["code"] == "export_expired"
    status = await db_session.scalar(
        text("SELECT status FROM legal_case_exports WHERE id = :id"), {"id": expired_id}
    )
    assert status == "expired"

    # Row caps fail closed: shrink the cap, then build a user export with too
    # many rows -> 409 row_cap_exceeded and an audited failed export.
    from app.services import gdpr_service

    monkeypatch.setattr(legal_service, "MAX_EXPORT_ROWS", 1)
    monkeypatch.setattr(gdpr_service, "_MAX_EXPORT_ROWS", 1)
    for index in range(2):
        db_session.add(
            models.Resume(
                id=str(uuid.uuid4()),
                user_id=subject_id,
                title=f"Overflow resume {index}",
                latex_content="\\documentclass{article}x\\end{document}",
            )
        )
    await db_session.commit()
    capped_issue = await _issue_export(client, legal_headers, case["id"])
    capped_download = await client.get(
        f"/legal/case-exports/{capped_issue['export']['id']}/download",
        headers={**legal_headers, "X-Legal-Export-Token": capped_issue["download_token"]},
    )
    assert capped_download.status_code == 409
    assert capped_download.json()["detail"]["code"] == "row_cap_exceeded"
    failed_row = (
        await db_session.execute(
            select(models.LegalCaseExport).where(
                models.LegalCaseExport.id == capped_issue["export"]["id"]
            )
        )
    ).scalar_one()
    await db_session.refresh(failed_row)
    assert failed_row.status == "failed"
    assert failed_row.failure_code == "row_cap_exceeded"
    failed_audit = await db_session.scalar(
        text(
            "SELECT count(*) FROM admin_audit_log "
            "WHERE action = 'legal.export.failed' AND target_id = :id"
        ),
        {"id": capped_issue["export"]["id"]},
    )
    assert failed_audit == 1


async def test_custody_log_over_limit_fails_closed(monkeypatch):
    calls = []

    async def fake_fetch(_db, sql, params=None):
        calls.append((sql, params))
        return [
            {
                "action": "legal.case.created",
                "target_type": "legal_case",
                "target_id": "case-1",
                "reason": "fixture",
                "actor_user_id": None,
                "actor_email": None,
                "created_at": datetime.now(timezone.utc),
            }
            for _ in range(legal_service.MAX_CUSTODY_ROWS + 1)
        ]

    monkeypatch.setattr(legal_service, "_fetch_rows", fake_fetch)
    with pytest.raises(legal_service.ExportBuildError) as exc:
        await legal_service._chain_of_custody(
            object(),
            case_id=str(uuid.uuid4()),
            export_id=str(uuid.uuid4()),
            generated_at=datetime.now(timezone.utc),
        )
    assert exc.value.code == "row_cap_exceeded"
    assert len(calls) == 1
    assert "ORDER BY created_at DESC" in calls[0][0]
    assert calls[0][1]["limit"] == legal_service.MAX_CUSTODY_ROWS + 1


@pytest.mark.parametrize(
    "collection,table",
    [
        ("identity_verifications", "identity_verifications"),
        ("application_outcome_events", "application_outcome_events"),
        ("application_candidate_signals", "application_candidate_signals"),
        ("surface_usage", "surface_usage_daily"),
    ],
)
async def test_strict_export_caps_include_new_private_collections(
    db_session: AsyncSession, monkeypatch, collection: str, table: str
):
    user_id, _ = await _create_user(
        db_session, email=f"test_legal_cap_{uuid.uuid4().hex}@example.com"
    )
    owner = await db_session.get(models.User, user_id)

    async def fake_fetch(_db, sql, params=None):
        if f"FROM {table}" in sql:
            return [{}, {}]
        return []

    monkeypatch.setattr(gdpr_service, "_fetch_rows", fake_fetch)
    monkeypatch.setattr(gdpr_service, "_MAX_EXPORT_ROWS", 0)
    with pytest.raises(gdpr_service.ExportRowCapExceeded) as exc:
        await gdpr_service.build_subject_export_data(
            db_session, owner, reference_id="cap-test", strict_caps=True
        )
    assert exc.value.collection == collection


# --------------------------------------------------------------------------- #
#  Migration metadata + immutability triggers                                  #
# --------------------------------------------------------------------------- #


def test_migration_and_models_declare_required_legal_schema():
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/0126_legal_cases_and_exports.py"
    )
    spec = importlib.util.spec_from_file_location("legal_migration", path)
    migration = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(migration)
    assert migration.revision == "0126_legal_cases_and_exports"
    assert migration.down_revision == "0125_application_outcome_signals"
    assert migration.LEGACY_CASE_NUMBER == "LEGACY-GDPR-LEGAL-HOLDS"
    assert migration.SCOPE_TYPES == ("user", "resume", "payment")

    from app.database.models import GdprLegalHold, LegalCase, LegalCaseExport

    assert "uq_legal_cases_case_number" in {
        constraint.name for constraint in LegalCase.__table__.constraints
    }
    export_constraints = {
        constraint.name for constraint in LegalCaseExport.__table__.constraints
    }
    assert "uq_legal_case_exports_token_hash" in {
        index.name for index in LegalCaseExport.__table__.indexes
    }
    hold_fks = {
        fk.target_fullname
        for fk in GdprLegalHold.__table__.foreign_keys
    }
    assert "legal_cases.id" in hold_fks
    assert "users.id" in hold_fks
    user_fk = next(
        fk for fk in GdprLegalHold.__table__.foreign_keys if fk.target_fullname == "users.id"
    )
    assert user_fk.ondelete == "RESTRICT"
    assert "ck_gdpr_legal_holds_scope_type" in {
        constraint.name for constraint in GdprLegalHold.__table__.constraints
    }
    assert "uq_gdpr_legal_holds_active_scope" in {
        index.name for index in GdprLegalHold.__table__.indexes
    }
    assert "uq_gdpr_legal_holds_active_user" not in {
        index.name for index in GdprLegalHold.__table__.indexes
    }
    assert export_constraints >= {"ck_legal_case_exports_status"}


async def test_legal_tables_and_holds_enforce_immutability(
    client: AsyncClient, db_session: AsyncSession
):
    _legal_id, legal_headers = await _legal_actor(db_session)
    subject_id, _ = await _create_user(db_session)
    case = await _create_case(client, legal_headers)
    hold = await client.post(
        f"/legal/cases/{case['id']}/holds",
        json={"scope_type": "user", "scope_id": subject_id, "reason": "Immutability hold"},
        headers=legal_headers,
    )
    assert hold.status_code == 201, hold.text
    hold_id = hold.json()["id"]

    with pytest.raises(DBAPIError):
        async with db_session.begin_nested():
            await db_session.execute(
                text("UPDATE legal_cases SET title = 'tampered' WHERE id = :id"),
                {"id": case["id"]},
            )
    with pytest.raises(DBAPIError):
        async with db_session.begin_nested():
            await db_session.execute(
                text("DELETE FROM legal_cases WHERE id = :id"), {"id": case["id"]}
            )
    with pytest.raises(DBAPIError):
        async with db_session.begin_nested():
            await db_session.execute(
                text("UPDATE gdpr_legal_holds SET reason = 'tampered' WHERE id = :id"),
                {"id": hold_id},
            )
    with pytest.raises(DBAPIError):
        async with db_session.begin_nested():
            await db_session.execute(
                text("DELETE FROM gdpr_legal_holds WHERE id = :id"), {"id": hold_id}
            )

    issued = await _issue_export(client, legal_headers, case["id"])
    export_id = issued["export"]["id"]
    with pytest.raises(DBAPIError):
        async with db_session.begin_nested():
            await db_session.execute(
                text("DELETE FROM legal_case_exports WHERE id = :id"), {"id": export_id}
            )

    released = await client.post(
        f"/legal/holds/{hold_id}/release",
        json={"reason": "Release for immutability check"},
        headers=legal_headers,
    )
    assert released.status_code == 200, released.text
    with pytest.raises(DBAPIError):
        async with db_session.begin_nested():
            await db_session.execute(
                text("UPDATE gdpr_legal_holds SET release_reason = 'rewritten' WHERE id = :id"),
                {"id": hold_id},
            )
    with pytest.raises(DBAPIError):
        async with db_session.begin_nested():
            await db_session.execute(
                text("UPDATE gdpr_legal_holds SET active = true, released_at = NULL, "
                     "released_by = NULL, released_email = NULL, release_reason = NULL "
                     "WHERE id = :id"),
                {"id": hold_id},
            )
