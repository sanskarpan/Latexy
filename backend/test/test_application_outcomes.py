"""Application-outcome signals, candidate priority signal, and employer ATS ingest.

Covers feature flag/admin boundaries, candidate ownership/status sync, event
summaries and explicit non-ghosting semantics, public signal privacy/revocation,
employer bearer auth/rate limits/idempotent correlation/email hashing, apply
provider correlation capture, migration shape, and admin audit coverage.
"""

from __future__ import annotations

import hashlib
import importlib.util
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import employer_outcome_routes
from app.api.admin_routes import PUBLIC_FLAG_KEYS
from app.core.feature_registry import get_feature
from app.database import models
from app.services import application_outcome_service as outcomes
from app.services import feature_flag_service as feature_flag_module
from app.services.feature_flag_service import (
    APPLICATION_OUTCOME_FLAGS,
    OPERATIONAL_FLAGS,
    RUNTIME_FLAGS,
    feature_flag_service,
)


@pytest.fixture(autouse=True)
async def _reset_outcome_flags(db_session: AsyncSession):
    yield
    try:
        await db_session.rollback()
    except Exception:
        pass
    await db_session.execute(
        text("UPDATE feature_flags SET enabled = false WHERE key = ANY(:keys)"),
        {"keys": sorted(APPLICATION_OUTCOME_FLAGS)},
    )
    await db_session.commit()
    feature_flag_module._cache.clear()
    feature_flag_module._sync_cache.clear()


async def _set_flag(db: AsyncSession, key: str, enabled: bool = True) -> None:
    result = await db.execute(
        text("UPDATE feature_flags SET enabled = :enabled WHERE key = :key"),
        {"key": key, "enabled": enabled},
    )
    assert result.rowcount == 1
    await db.commit()


async def _create_app(
    client: AsyncClient,
    headers: dict,
    *,
    company: str = "Acme Corp",
    role: str = "Engineer",
) -> dict:
    response = await client.post(
        "/tracker/applications",
        json={"company_name": company, "role_title": role},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _admin_headers(db: AsyncSession) -> dict[str, str]:
    user_id = str(uuid.uuid4())
    email = f"test_outcome_admin_{uuid.uuid4().hex}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, subscription_plan, "
            "subscription_status, trial_used) VALUES "
            "(:id, :email, 'Outcome Admin', 'admin', true, 'free', 'active', false)"
        ),
        {"id": user_id, "email": email},
    )
    token = f"test_sess_outcome_admin_{uuid.uuid4().hex}"
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) VALUES (:id, :uid, :exp, :tok)'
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


async def _create_integration(
    client: AsyncClient,
    admin_headers: dict,
    *,
    provider: str = "greenhouse",
    name: str | None = None,
    company_token: str = "acme",
) -> dict:
    response = await client.post(
        "/admin/employer-integrations",
        json={
            "name": name or f"ATS integration {uuid.uuid4().hex[:8]}",
            "provider": provider,
            "company_token": company_token,
            "reason": "Connect ATS for outcome pilot",
        },
        headers=admin_headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _seed_submission(
    db: AsyncSession,
    *,
    user_id: str,
    platform: str = "greenhouse",
    platform_job_id: str = "job-123",
    external_application_id: str | None = "ext-app-1",
    applicant_email_hash: str | None = None,
    status: str = "submitted",
    with_tracker: bool = True,
    company_token: str = "acme",
) -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    tracker = models.JobApplication(
        id=str(uuid.uuid4()),
        user_id=user_id,
        company_name="Correlated Co",
        role_title="Platform Engineer",
        status="applied",
        applied_at=now - timedelta(days=4),
        created_at=now - timedelta(days=4),
        updated_at=now - timedelta(days=4),
    )
    db.add(tracker)
    await db.flush()
    submission = models.ApplicationSubmission(
        id=str(uuid.uuid4()),
        user_id=user_id,
        resume_id=None,
        job_tracker_id=tracker.id if with_tracker else None,
        platform=platform,
        platform_job_id=platform_job_id,
        application_url=(
            f"https://boards.greenhouse.io/{company_token}/jobs/{platform_job_id}"
            if platform == "greenhouse"
            else f"https://jobs.lever.co/{company_token}/{platform_job_id}"
        ),
        status=status,
        submitted_at=now - timedelta(days=4),
        external_application_id=external_application_id,
        applicant_email_hash=applicant_email_hash,
    )
    db.add(submission)
    await db.commit()
    return tracker.id, submission.id


# --------------------------------------------------------------------------- #
#  Feature flags and admin toggles                                            #
# --------------------------------------------------------------------------- #


async def test_outcome_flags_are_admin_only_default_off_and_uncached(
    client: AsyncClient, db_session: AsyncSession
):
    rows = (
        await db_session.execute(
            select(models.FeatureFlag.key, models.FeatureFlag.enabled).where(
                models.FeatureFlag.key.in_(APPLICATION_OUTCOME_FLAGS)
            )
        )
    ).all()
    assert {row[0] for row in rows} == set(APPLICATION_OUTCOME_FLAGS)
    assert all(row[1] is False for row in rows)

    for key in APPLICATION_OUTCOME_FLAGS:
        assert await feature_flag_service.get_flag(key, db_session) is False
    assert APPLICATION_OUTCOME_FLAGS.isdisjoint(OPERATIONAL_FLAGS)
    assert APPLICATION_OUTCOME_FLAGS.isdisjoint(PUBLIC_FLAG_KEYS)
    assert RUNTIME_FLAGS == OPERATIONAL_FLAGS | APPLICATION_OUTCOME_FLAGS
    assert get_feature("tracker_candidate_outcomes") is None

    public = await client.get("/config/feature-flags")
    assert public.status_code == 200
    for key in APPLICATION_OUTCOME_FLAGS:
        assert key not in public.json()

    admin_headers = await _admin_headers(db_session)
    listed = await client.get("/admin/feature-flags", headers=admin_headers)
    assert listed.status_code == 200
    listed_keys = {item["key"] for item in listed.json()}
    assert APPLICATION_OUTCOME_FLAGS <= listed_keys
    assert OPERATIONAL_FLAGS <= listed_keys
    assert listed_keys <= RUNTIME_FLAGS

    # Even a poisoned cache entry must not mask an immediate admin toggle.
    feature_flag_module._cache["tracker_candidate_outcomes"] = (False, time.monotonic() + 600)
    patched = await client.patch(
        "/admin/feature-flags/tracker_candidate_outcomes",
        json={"enabled": True, "reason": "Pilot outcome signals"},
        headers=admin_headers,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["enabled"] is True
    assert await feature_flag_service.get_flag("tracker_candidate_outcomes", db_session) is True

    # Direct DB off is observed immediately (no TTL cache).
    await _set_flag(db_session, "tracker_candidate_outcomes", False)
    assert await feature_flag_service.get_flag("tracker_candidate_outcomes", db_session) is False

    audit = (
        await db_session.execute(
            select(models.AdminAuditLog).where(
                models.AdminAuditLog.action == "feature_flag.update",
                models.AdminAuditLog.target_id == "tracker_candidate_outcomes",
            )
        )
    ).scalars().all()
    assert any(row.after_state == {"enabled": True} for row in audit)

    # Non-admin callers cannot toggle or read the admin list.
    user = await client.patch(
        "/admin/feature-flags/tracker_candidate_outcomes",
        json={"enabled": True, "reason": "Not allowed"},
    )
    assert user.status_code == 401
    non_admin = await _create_plain_user_headers(db_session)
    forbidden = await client.patch(
        "/admin/feature-flags/tracker_candidate_outcomes",
        json={"enabled": True, "reason": "Not allowed"},
        headers=non_admin,
    )
    assert forbidden.status_code == 403


async def _create_plain_user_headers(db: AsyncSession) -> dict:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, email_verified, subscription_plan, "
            "subscription_status, trial_used) VALUES "
            "(:id, :email, 'Plain User', true, 'free', 'active', false)"
        ),
        {"id": user_id, "email": f"test_outcome_user_{uuid.uuid4().hex}@example.com"},
    )
    token = f"test_sess_outcome_user_{uuid.uuid4().hex}"
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) VALUES (:id, :uid, :exp, :tok)'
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


async def test_outcome_flags_fail_closed_on_missing_row_db_error_and_sync():
    db_unavailable = AsyncMock()
    db_unavailable.execute.side_effect = RuntimeError("db down")
    db_unavailable.rollback = AsyncMock()
    assert await feature_flag_service.get_flag("tracker_candidate_signal", db_unavailable) is False
    assert db_unavailable.rollback.await_count == 1

    db_missing = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db_missing.execute.return_value = result
    assert await feature_flag_service.get_flag("tracker_employer_outcomes", db_missing) is False

    # Sync readers never touch Redis/cache for admin-only outcome gates.
    feature_flag_module._sync_cache["tracker_candidate_signal"] = (True, time.monotonic() + 600)
    assert feature_flag_service.sync_get_flag("tracker_candidate_signal") is False
    assert feature_flag_service.sync_get_flag("tracker_employer_outcomes") is False


# --------------------------------------------------------------------------- #
#  Candidate outcomes, ownership, status sync, delete                          #
# --------------------------------------------------------------------------- #


async def test_candidate_outcome_lifecycle_with_auth(
    client: AsyncClient, db_session: AsyncSession, auth_headers: dict, auth_headers2: dict
):
    await _set_flag(db_session, "tracker_candidate_outcomes", True)
    first = await _create_app(client, auth_headers, company="Status Co")
    second = await _create_app(client, auth_headers, company="Silent Co")
    third = await _create_app(client, auth_headers, company="Offer Co")

    caps = await client.get("/tracker/outcomes/capabilities", headers=auth_headers)
    assert caps.status_code == 200
    assert caps.json()["candidate_outcomes"] is True
    assert caps.json()["candidate_signal"] is False
    assert caps.json()["employer_outcomes"] is False

    initial = await client.get(f"/tracker/applications/{first['id']}/outcomes", headers=auth_headers)
    assert initial.status_code == 200
    assert "ghosted" not in initial.json()["summary"]
    assert initial.json()["events"] == []
    assert initial.json()["candidate_signal"]["share_url"] is None

    # Ownership: another user cannot read or write the application's outcomes.
    assert (
        await client.get(f"/tracker/applications/{first['id']}/outcomes", headers=auth_headers2)
    ).status_code == 404
    assert (
        await client.post(
            f"/tracker/applications/{first['id']}/outcomes",
            json={"event": "interview", "note": "Not mine"},
            headers=auth_headers2,
        )
    ).status_code == 404

    # Validation: reasons only for rejected, allowlisted reason, bounded note.
    bad_reason = await client.post(
        f"/tracker/applications/{first['id']}/outcomes",
        json={"event": "interview", "reason_code": "timing"},
        headers=auth_headers,
    )
    assert bad_reason.status_code == 422
    bad_reason_value = await client.post(
        f"/tracker/applications/{first['id']}/outcomes",
        json={"event": "rejected", "reason_code": "not_allowlisted"},
        headers=auth_headers,
    )
    assert bad_reason_value.status_code == 422
    long_note = await client.post(
        f"/tracker/applications/{first['id']}/outcomes",
        json={"event": "interview", "note": "x" * 501},
        headers=auth_headers,
    )
    assert long_note.status_code == 422
    bad_event = await client.post(
        f"/tracker/applications/{first['id']}/outcomes",
        json={"event": "viewed"},
        headers=auth_headers,
    )
    assert bad_event.status_code == 422
    future = await client.post(
        f"/tracker/applications/{first['id']}/outcomes",
        json={
            "event": "interview",
            "occurred_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        },
        headers=auth_headers,
    )
    assert future.status_code == 422

    rejected = await client.post(
        f"/tracker/applications/{first['id']}/outcomes",
        json={
            "event": "rejected",
            "reason_code": "qualifications",
            "note": "  Recruiter said experience mismatch  ",
        },
        headers=auth_headers,
    )
    assert rejected.status_code == 201, rejected.text
    rejected_body = rejected.json()
    assert rejected_body["event"]["source"] == "candidate"
    assert rejected_body["event"]["reason_code"] == "qualifications"
    assert rejected_body["event"]["note"] == "Recruiter said experience mismatch"
    assert rejected_body["application"]["status"] == "rejected"

    # update_tracker_status=false stores the event without mutating status.
    no_sync = await client.post(
        f"/tracker/applications/{first['id']}/outcomes",
        json={
            "event": "offer",
            "update_tracker_status": False,
            "note": "Verbal offer; not updating tracker yet",
        },
        headers=auth_headers,
    )
    assert no_sync.status_code == 201
    assert no_sync.json()["application"]["status"] == "rejected"

    # interview / no_response never mutate tracker status.
    interview = await client.post(
        f"/tracker/applications/{second['id']}/outcomes",
        json={"event": "interview"},
        headers=auth_headers,
    )
    assert interview.status_code == 201
    assert interview.json()["application"]["status"] == "applied"
    no_response = await client.post(
        f"/tracker/applications/{second['id']}/outcomes",
        json={"event": "no_response", "note": "No reply after 3 weeks"},
        headers=auth_headers,
    )
    assert no_response.status_code == 201
    assert no_response.json()["application"]["status"] == "applied"

    # withdrawn maps status and offer maps status.
    offer = await client.post(
        f"/tracker/applications/{third['id']}/outcomes",
        json={"event": "offer"},
        headers=auth_headers,
    )
    assert offer.status_code == 201
    assert offer.json()["application"]["status"] == "offer"
    withdrawn = await client.post(
        f"/tracker/applications/{third['id']}/outcomes",
        json={"event": "withdrawn"},
        headers=auth_headers,
    )
    assert withdrawn.status_code == 201
    assert withdrawn.json()["application"]["status"] == "withdrawn"

    view = await client.get(f"/tracker/applications/{second['id']}/outcomes", headers=auth_headers)
    assert view.status_code == 200
    body = view.json()
    assert body["summary"]["candidate_no_response_reported"] is True
    assert body["summary"]["employer_viewed_at"] is None
    assert body["summary"]["first_employer_response_at"] is None
    assert body["summary"]["days_to_first_employer_response"] is None
    assert "ghosted" not in body["summary"]
    assert {event["event"] for event in body["events"]} == {"no_response", "interview"}

    # Candidate-only delete; owner checks; another user gets 404.
    event_id = no_response.json()["event"]["id"]
    assert (
        await client.delete(
            f"/tracker/applications/{second['id']}/outcomes/{event_id}",
            headers=auth_headers2,
        )
    ).status_code == 404
    deleted = await client.delete(
        f"/tracker/applications/{second['id']}/outcomes/{event_id}",
        headers=auth_headers,
    )
    assert deleted.status_code == 204
    after_delete = await client.get(
        f"/tracker/applications/{second['id']}/outcomes", headers=auth_headers
    )
    assert after_delete.json()["summary"]["candidate_no_response_reported"] is False
    assert all(item["id"] != event_id for item in after_delete.json()["events"])

    # Tracker list/get include batched outcome summary, stats.response_rate stays computed as before.
    listing = await client.get("/tracker/applications?flat=true", headers=auth_headers)
    listed = {item["id"]: item for item in listing.json()}
    assert listed[first["id"]]["outcome_summary"]["priority"] is False
    assert "outcome_summary" in listed[first["id"]]
    fetched = await client.get(f"/tracker/applications/{first['id']}", headers=auth_headers)
    assert fetched.json()["outcome_summary"]["visible_to_employer"] is False
    stats = await client.get("/tracker/stats", headers=auth_headers)
    assert stats.status_code == 200
    assert stats.json()["response_rate"] == 0.0  # unchanged status-based calculation

    # Flag off disables writes and reads (owner data remains intact in DB).
    await _set_flag(db_session, "tracker_candidate_outcomes", False)
    assert (
        await client.post(
            f"/tracker/applications/{first['id']}/outcomes",
            json={"event": "interview"},
            headers=auth_headers,
        )
    ).status_code == 404
    assert (
        await client.get(f"/tracker/applications/{first['id']}/outcomes", headers=auth_headers)
    ).status_code == 404
    assert (
        await client.delete(
            f"/tracker/applications/{first['id']}/outcomes/{rejected_body['event']['id']}",
            headers=auth_headers,
        )
    ).status_code == 404


async def test_candidate_cannot_delete_employer_event(
    client: AsyncClient, db_session: AsyncSession, auth_headers: dict
):
    await _set_flag(db_session, "tracker_candidate_outcomes", True)
    await _set_flag(db_session, "tracker_employer_outcomes", True)
    app = await _create_app(client, auth_headers)
    # Resolve user id from /me-like session is avoided; use DB lookup by app user_id.
    user_id = app["user_id"]
    suffix = uuid.uuid4().hex
    job_id = f"job-delete-employer-{suffix}"
    external_id = f"ext-delete-employer-{suffix}"
    tracker_id, _ = await _seed_submission(
        db_session,
        user_id=user_id,
        platform="greenhouse",
        platform_job_id=job_id,
        external_application_id=external_id,
    )
    admin_headers = await _admin_headers(db_session)
    integration = await _create_integration(client, admin_headers, provider="greenhouse")
    correlated = await outcomes.correlate_submission(
        db_session,
        provider="greenhouse",
        job_id=job_id,
        company_token="acme",
        external_application_id=external_id,
    )
    assert correlated is not None
    response = await client.post(
        "/employer/v1/outcomes",
        json={
            "job_id": job_id,
            "external_application_id": external_id,
            "events": [
                {
                    "event_id": "evt-del-emp",
                    "type": "rejected",
                    "occurred_at": datetime.now(timezone.utc).isoformat(),
                    "reason_code": "timing",
                }
            ],
        },
        headers={"Authorization": f"Bearer {integration['api_key']}"},
    )
    assert response.status_code == 202, response.text
    employer_event = (
        await db_session.execute(
            select(models.ApplicationOutcomeEvent).where(
                models.ApplicationOutcomeEvent.application_id == tracker_id
            )
        )
    ).scalars().one()
    attempted = await client.delete(
        f"/tracker/applications/{tracker_id}/outcomes/{employer_event.id}",
        headers={"Authorization": auth_headers["Authorization"]},
    )
    assert attempted.status_code == 404
    assert await db_session.scalar(
        select(models.ApplicationOutcomeEvent.id).where(
            models.ApplicationOutcomeEvent.id == employer_event.id
        )
    ) == employer_event.id


# --------------------------------------------------------------------------- #
#  Summaries and no-ghosting semantics                                        #
# --------------------------------------------------------------------------- #


def test_summarize_events_uses_only_employer_rows_for_employer_timeline_and_days():
    applied = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    events = [
        {"source": "candidate", "event": "no_response", "occurred_at": applied + timedelta(days=9)},
        {"source": "employer", "event": "viewed", "occurred_at": applied + timedelta(days=1)},
        {"source": "employer", "event": "viewed", "occurred_at": applied + timedelta(days=2)},
        {"source": "employer", "event": "downloaded", "occurred_at": applied + timedelta(days=1, hours=3)},
        {"source": "employer", "event": "responded", "occurred_at": applied + timedelta(days=3)},
        {
            "source": "employer",
            "event": "rejected",
            "reason_code": "timing",
            "occurred_at": applied + timedelta(days=5),
        },
    ]
    summary = outcomes.summarize_events(events, applied)
    assert summary["employer_viewed_at"] == (applied + timedelta(days=1)).isoformat()
    assert summary["employer_downloaded_at"] == (applied + timedelta(days=1, hours=3)).isoformat()
    assert summary["first_employer_response_at"] == (applied + timedelta(days=3)).isoformat()
    assert summary["days_to_first_employer_response"] == 3
    assert summary["latest_employer_event"]["event"] == "rejected"
    assert summary["latest_employer_event"]["reason_code"] == "timing"
    assert summary["candidate_no_response_reported"] is True
    assert "ghosted" not in summary

    candidate_only = outcomes.summarize_events(
        [
            {"source": "candidate", "event": "interview", "occurred_at": applied + timedelta(days=2)},
            {"source": "candidate", "event": "no_response", "occurred_at": applied + timedelta(days=4)},
        ],
        applied,
    )
    assert candidate_only["employer_viewed_at"] is None
    assert candidate_only["employer_downloaded_at"] is None
    assert candidate_only["first_employer_response_at"] is None
    assert candidate_only["days_to_first_employer_response"] is None
    assert candidate_only["latest_employer_event"] is None
    assert candidate_only["candidate_no_response_reported"] is True
    assert "ghosted" not in candidate_only


def test_split_events_do_not_let_candidate_report_drive_employer_responsiveness():
    applied = datetime(2026, 1, 1, tzinfo=timezone.utc)
    summary = outcomes.summarize_events(
        [
            {"source": "candidate", "event": "rejected", "reason_code": "other", "occurred_at": applied + timedelta(days=1)},
        ],
        applied,
    )
    assert summary["first_employer_response_at"] is None
    assert summary["days_to_first_employer_response"] is None
    assert summary["candidate_no_response_reported"] is False


# --------------------------------------------------------------------------- #
#  Candidate priority signal and public page boundary                        #
# --------------------------------------------------------------------------- #


async def test_candidate_signal_validation_revoke_and_public_flag_boundary(
    client: AsyncClient, db_session: AsyncSession, auth_headers: dict, auth_headers2: dict
):
    await _set_flag(db_session, "tracker_candidate_outcomes", True)
    await _set_flag(db_session, "tracker_candidate_signal", True)
    app = await _create_app(
        client,
        auth_headers,
        company="Secret Company Name",
        role="Secret Role Title",
    )
    app_id = app["id"]
    assert (
        await client.put(
            f"/tracker/applications/{app_id}/candidate-signal",
            json={"priority": False, "visible_to_employer": True},
            headers=auth_headers,
        )
    ).status_code == 422
    assert (
        await client.put(
            f"/tracker/applications/{app_id}/candidate-signal",
            json={},
            headers=auth_headers,
        )
    ).status_code == 422
    assert (
        await client.put(
            f"/tracker/applications/{app_id}/candidate-signal",
            json={"priority": True},
            headers=auth_headers2,
        )
    ).status_code == 404

    priority = await client.put(
        f"/tracker/applications/{app_id}/candidate-signal",
        json={"priority": True},
        headers=auth_headers,
    )
    assert priority.status_code == 200, priority.text
    assert priority.json()["priority"] is True
    assert priority.json()["visible_to_employer"] is False
    assert priority.json()["share_url"] is None

    shared = await client.put(
        f"/tracker/applications/{app_id}/candidate-signal",
        json={"priority": True, "visible_to_employer": True},
        headers=auth_headers,
    )
    assert shared.status_code == 200
    share_url = shared.json()["share_url"]
    assert share_url and "/application-signal/" in share_url
    old_token = share_url.rsplit("/", 1)[-1]
    row = (
        await db_session.execute(
            select(models.ApplicationCandidateSignal).where(
                models.ApplicationCandidateSignal.application_id == app_id
            )
        )
    ).scalar_one()
    await db_session.refresh(row)
    assert row.share_token == old_token
    assert row.visible_to_employer is True
    assert row.priority is True
    assert row.share_token_created_at is not None

    # Cannot remove priority while sharing remains visible.
    assert (
        await client.put(
            f"/tracker/applications/{app_id}/candidate-signal",
            json={"priority": False},
            headers=auth_headers,
        )
    ).status_code == 422

    # Public page returns only allowlisted fields, no company/role/events/notes/token.
    resume_views_before = await db_session.scalar(text("SELECT count(*) FROM resume_views"))
    public = await client.get(f"/application-signal/{old_token}")
    assert public.status_code == 200, public.text
    body = public.json()
    assert set(body) == {"priority", "label", "disclosure"}
    assert body["priority"] is True
    assert public.headers["cache-control"] == "no-store"
    assert "noindex" in public.headers["x-robots-tag"]
    rendered = public.text.lower()
    for forbidden in ("secret company name", "secret role title", old_token.lower(), "email", "notes"):
        assert forbidden not in rendered
    assert await db_session.scalar(text("SELECT count(*) FROM resume_views")) == resume_views_before

    # Revocation clears the token permanently; old link is 404 and re-share mints new token.
    revoked = await client.put(
        f"/tracker/applications/{app_id}/candidate-signal",
        json={"priority": True, "visible_to_employer": False},
        headers=auth_headers,
    )
    assert revoked.status_code == 200
    assert revoked.json()["share_url"] is None
    row = (
        await db_session.execute(
            select(models.ApplicationCandidateSignal).where(
                models.ApplicationCandidateSignal.application_id == app_id
            )
        )
    ).scalar_one()
    await db_session.refresh(row)
    assert row.share_token is None
    assert row.share_token_created_at is None
    assert (await client.get(f"/application-signal/{old_token}")).status_code == 404

    reshared = await client.put(
        f"/tracker/applications/{app_id}/candidate-signal",
        json={"priority": True, "visible_to_employer": True},
        headers=auth_headers,
    )
    assert reshared.status_code == 200
    new_url = reshared.json()["share_url"]
    new_token = new_url.rsplit("/", 1)[-1]
    assert new_token != old_token
    assert (await client.get(f"/application-signal/{old_token}")).status_code == 404
    assert (await client.get(f"/application-signal/{new_token}")).status_code == 200

    # Flag off makes every public link (valid or garbage) an identical 404.
    await _set_flag(db_session, "tracker_candidate_signal", False)
    off_valid = await client.get(f"/application-signal/{new_token}")
    off_invalid = await client.get("/application-signal/not-a-real-token-but-long-enough")
    assert off_valid.status_code == 404
    assert off_invalid.status_code == 404
    assert off_valid.json() == off_invalid.json() == {"detail": "Signal not found"}
    assert off_valid.headers["cache-control"] == "no-store"

    # Signal flag off blocks owner writes too.
    assert (
        await client.put(
            f"/tracker/applications/{app_id}/candidate-signal",
            json={"priority": False, "visible_to_employer": False},
            headers=auth_headers,
        )
    ).status_code == 404

    # Visibility requires priority even if hidden route is off (service guard).
    await _set_flag(db_session, "tracker_candidate_signal", True)
    assert outcomes.normalize_event_type("response", "employer") == "responded"


# --------------------------------------------------------------------------- #
#  Employer admin integration create/list/revoke/audit + key handling         #
# --------------------------------------------------------------------------- #


async def test_employer_integration_admin_key_once_hash_list_revoke_and_audit(
    client: AsyncClient, db_session: AsyncSession, auth_headers: dict
):
    # Non-admin cannot create/list/revoke.
    denied = await client.post(
        "/admin/employer-integrations",
        json={
            "name": "Nope",
            "provider": "greenhouse",
            "company_token": "acme",
            "reason": "Not admin",
        },
        headers=auth_headers,
    )
    assert denied.status_code == 403
    admin_headers = await _admin_headers(db_session)
    invalid_company = await client.post(
        "/admin/employer-integrations",
        json={
            "name": "Bad company token",
            "provider": "greenhouse",
            "company_token": "Acme Inc!",
            "reason": "Validate company binding",
        },
        headers=admin_headers,
    )
    assert invalid_company.status_code == 422

    created = await _create_integration(
        client,
        admin_headers,
        provider="greenhouse",
        name="Greenhouse Pilot",
        company_token="acme",
    )
    raw_key = created["api_key"]
    assert raw_key.startswith("lx_emp_")
    assert created["key_prefix"] == raw_key[:16]
    assert created["company_token"] == "acme"
    assert "key_hash" not in created
    assert created["is_active"] is True

    row = (
        await db_session.execute(
            select(models.EmployerIntegration).where(
                models.EmployerIntegration.id == created["id"]
            )
        )
    ).scalar_one()
    await db_session.refresh(row)
    assert row.key_hash == hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    assert raw_key not in (row.name, row.key_prefix, row.key_hash)

    # List metadata never returns raw key/hash.
    listed = await client.get("/admin/employer-integrations", headers=admin_headers)
    assert listed.status_code == 200
    listed_text = listed.text
    assert raw_key not in listed_text
    assert row.key_hash not in listed_text
    assert created["key_prefix"] in listed_text

    audit = (
        await db_session.execute(
            select(models.AdminAuditLog).where(
                models.AdminAuditLog.action == "employer_integration.create",
                models.AdminAuditLog.target_id == created["id"],
            )
        )
    ).scalars().one()
    serialized_audit = f"{audit.after_state} {audit.event_metadata} {audit.before_state}"
    assert raw_key not in serialized_audit
    assert row.key_hash not in serialized_audit
    assert audit.after_state["provider"] == "greenhouse"
    assert audit.after_state["company"] == "acme"

    # Revoke requires reason and records audit; missing id 404.
    assert (
        await client.post(
            f"/admin/employer-integrations/{uuid.uuid4()}/revoke",
            json={"reason": "Missing integration"},
            headers=admin_headers,
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/admin/employer-integrations/{created['id']}/revoke",
            json={"reason": "x"},
            headers=admin_headers,
        )
    ).status_code == 422
    revoked = await client.post(
        f"/admin/employer-integrations/{created['id']}/revoke",
        json={"reason": "Pilot ended; revoke key"},
        headers=admin_headers,
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["is_active"] is False
    revoke_audit = (
        await db_session.execute(
            select(models.AdminAuditLog).where(
                models.AdminAuditLog.action == "employer_integration.revoke",
                models.AdminAuditLog.target_id == created["id"],
            )
        )
    ).scalars().one()
    assert revoke_audit.before_state == {"is_active": True}
    assert revoke_audit.after_state == {"is_active": False}


# --------------------------------------------------------------------------- #
#  Employer ingest auth, flag, rate limit, validation, idempotency, correlation
# --------------------------------------------------------------------------- #


async def test_employer_ingest_auth_flag_rate_and_validation(
    client: AsyncClient, db_session: AsyncSession, auth_headers: dict, monkeypatch: pytest.MonkeyPatch
):
    admin_headers = await _admin_headers(db_session)
    integration = await _create_integration(client, admin_headers, provider="greenhouse")
    key_headers = {"Authorization": f"Bearer {integration['api_key']}"}
    body = {
        "job_id": "job-auth",
        "external_application_id": "ext-auth",
        "events": [
            {
                "event_id": "evt-auth-1",
                "type": "viewed",
                "occurred_at": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }
    assert (await client.post("/employer/v1/outcomes", json=body)).status_code == 401
    assert (
        await client.post(
            "/employer/v1/outcomes",
            json=body,
            headers={"Authorization": "Bearer lx_emp_wrong_key"},
        )
    ).status_code == 401
    assert (
        await client.post(
            "/employer/v1/outcomes", json=body, headers={"Authorization": "Basic abc"}
        )
    ).status_code == 401

    # Flag defaults off (403) after valid authentication, before Redis rate limit.
    assert (await client.post("/employer/v1/outcomes", json=body, headers=key_headers)).status_code == 403

    await _set_flag(db_session, "tracker_employer_outcomes", True)
    # Validation errors never touch state and use uniform generic details.
    assert (
        await client.post(
            "/employer/v1/outcomes",
            json={**body, "external_application_id": None},
            headers=key_headers,
        )
    ).status_code == 422
    assert (
        await client.post(
            "/employer/v1/outcomes",
            json={**body, "applicant_email": "also@example.com"},
            headers=key_headers,
        )
    ).status_code == 422
    assert (
        await client.post(
            "/employer/v1/outcomes",
            json={**body, "events": []},
            headers=key_headers,
        )
    ).status_code == 422
    too_many = [
        {
            "event_id": f"evt-many-{index}",
            "type": "viewed",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
        }
        for index in range(51)
    ]
    assert (
        await client.post(
            "/employer/v1/outcomes",
            json={**body, "events": too_many},
            headers=key_headers,
        )
    ).status_code == 422
    assert (
        await client.post(
            "/employer/v1/outcomes",
            json={
                **body,
                "events": [
                    {
                        "event_id": "evt-future",
                        "type": "viewed",
                        "occurred_at": (
                            datetime.now(timezone.utc) + timedelta(minutes=6)
                        ).isoformat(),
                    }
                ],
            },
            headers=key_headers,
        )
    ).status_code == 422
    assert (
        await client.post(
            "/employer/v1/outcomes",
            json={
                **body,
                "events": [
                    {
                        "event_id": "evt-reason",
                        "type": "viewed",
                        "occurred_at": datetime.now(timezone.utc).isoformat(),
                        "reason_code": "timing",
                    }
                ],
            },
            headers=key_headers,
        )
    ).status_code == 422
    assert (
        await client.post(
            "/employer/v1/outcomes",
            json={
                **body,
                "events": [
                    {
                        "event_id": "evt-note",
                        "type": "viewed",
                        "occurred_at": datetime.now(timezone.utc).isoformat(),
                        "note": "employer note not allowed",
                    }
                ],
            },
            headers=key_headers,
        )
    ).status_code == 422
    assert (
        await client.post(
            "/employer/v1/outcomes",
            json={
                **body,
                "events": [
                    {
                        "event_id": "evt-bad-type",
                        "type": "no_response",
                        "occurred_at": datetime.now(timezone.utc).isoformat(),
                    }
                ],
            },
            headers=key_headers,
        )
    ).status_code == 422

    # Per-integration Redis rate limit (fresh integration + limit 1).
    monkeypatch.setattr(employer_outcome_routes, "EMPLOYER_RATE_LIMIT_PER_MINUTE", 1)
    limited_integration = await _create_integration(client, admin_headers, provider="lever")
    limited_headers = {"Authorization": f"Bearer {limited_integration['api_key']}"}
    limited_body = {
        "job_id": f"job-rate-{uuid.uuid4().hex}",
        "external_application_id": f"ext-rate-{uuid.uuid4().hex}",
        "events": [
            {
                "event_id": "evt-rate-1",
                "type": "viewed",
                "occurred_at": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }
    first = await client.post("/employer/v1/outcomes", json=limited_body, headers=limited_headers)
    assert first.status_code == 202, first.text
    second = await client.post("/employer/v1/outcomes", json=limited_body, headers=limited_headers)
    assert second.status_code == 429


async def test_employer_ingest_correlation_idempotency_uniform_202_and_no_email_leak(
    client: AsyncClient,
    db_session: AsyncSession,
    auth_headers: dict,
    caplog: pytest.LogCaptureFixture,
):
    await _set_flag(db_session, "tracker_employer_outcomes", True)
    app = await _create_app(client, auth_headers)
    user_id = app["user_id"]
    raw_email = "  Applicant.User@Example.COM  "
    suffix = uuid.uuid4().hex
    job_corr = f"job-corr-{suffix}"
    ext_corr = f"ext-corr-{suffix}"
    job_email = f"job-email-{suffix}"
    job_ambiguous = f"job-ambiguous-{suffix}"
    job_pending = f"job-pending-{suffix}"
    ext_pending = f"ext-pending-{suffix}"
    job_no_tracker = f"job-no-tracker-{suffix}"
    ext_no_tracker = f"ext-no-tracker-{suffix}"
    email_hash = outcomes.hash_applicant_email(raw_email)
    tracker_id, submission_id = await _seed_submission(
        db_session,
        user_id=user_id,
        platform="greenhouse",
        platform_job_id=job_corr,
        external_application_id=ext_corr,
        applicant_email_hash=email_hash,
    )
    admin_headers = await _admin_headers(db_session)
    integration = await _create_integration(client, admin_headers, provider="greenhouse")
    key_headers = {"Authorization": f"Bearer {integration['api_key']}"}
    now = datetime.now(timezone.utc)
    events = [
        {
            "event_id": "evt-view-1",
            "type": "viewed",
            "occurred_at": (now - timedelta(days=2)).isoformat(),
        },
        {
            "event_id": "evt-download-1",
            "type": "downloaded",
            "occurred_at": (now - timedelta(days=2) + timedelta(hours=2)).isoformat(),
        },
        {
            "event_id": "evt-reject-1",
            "type": "rejected",
            "occurred_at": (now - timedelta(days=1)).isoformat(),
            "reason_code": "experience",
        },
    ]

    caplog.set_level(logging.DEBUG)
    matched = await client.post(
        "/employer/v1/outcomes",
        json={
            "job_id": job_corr,
            "external_application_id": ext_corr,
            "events": events,
        },
        headers=key_headers,
    )
    assert matched.status_code == 202, matched.text
    assert matched.json() == {"status": "accepted", "received": 3}
    assert raw_email not in matched.text
    assert raw_email.lower() not in caplog.text.lower()

    # Employer events never mutate tracker status and are source="employer".
    tracker = (
        await db_session.execute(
            select(models.JobApplication).where(models.JobApplication.id == tracker_id)
        )
    ).scalar_one()
    await db_session.refresh(tracker)
    assert tracker.status == "applied"
    stored = (
        await db_session.execute(
            select(models.ApplicationOutcomeEvent)
            .where(models.ApplicationOutcomeEvent.application_id == tracker_id)
            .order_by(models.ApplicationOutcomeEvent.occurred_at)
        )
    ).scalars().all()
    assert {row.source for row in stored} == {"employer"}
    assert all(row.note is None for row in stored)

    # Summary/days derive only from employer events; no ghosted key.
    summaries = await outcomes.load_outcome_summaries(db_session, [tracker_id], user_id=user_id)
    summary = summaries[tracker_id]
    assert summary["employer_viewed_at"] is not None
    assert summary["employer_downloaded_at"] is not None
    assert summary["first_employer_response_at"] is not None
    assert summary["days_to_first_employer_response"] >= 0
    assert summary["latest_employer_event"]["event"] == "rejected"
    assert summary["latest_employer_event"]["reason_code"] == "experience"
    assert "ghosted" not in summary

    # Dedupe: replaying same integration/event ids is 202 with no new rows.
    replay = await client.post(
        "/employer/v1/outcomes",
        json={
            "job_id": job_corr,
            "external_application_id": ext_corr,
            "events": events,
        },
        headers=key_headers,
    )
    assert replay.status_code == 202
    assert replay.json() == {"status": "accepted", "received": 3}
    replay_count = await db_session.scalar(
        select(func.count()).select_from(models.ApplicationOutcomeEvent).where(
            models.ApplicationOutcomeEvent.application_id == tracker_id
        )
    )
    assert int(replay_count) == 3

    # Email correlation normalizes strip+casefold; raw email never persisted/logged.
    tracker2_id, _ = await _seed_submission(
        db_session,
        user_id=user_id,
        platform="lever",
        platform_job_id=job_email,
        external_application_id=None,
        applicant_email_hash=outcomes.hash_applicant_email(raw_email),
    )
    lever_integration = await _create_integration(client, admin_headers, provider="lever")
    lever_headers = {"Authorization": f"Bearer {lever_integration['api_key']}"}
    email_matched = await client.post(
        "/employer/v1/outcomes",
        json={
            "job_id": job_email,
            "applicant_email": "  APPLICANT.USER@example.com ",
            "events": [
                {
                    "event_id": "evt-email-1",
                    "type": "responded",
                    "occurred_at": now.isoformat(),
                }
            ],
        },
        headers=lever_headers,
    )
    assert email_matched.status_code == 202, email_matched.text
    assert "applicant.user@example.com" not in email_matched.text.lower()
    assert "applicant.user@example.com" not in caplog.text.lower()
    rows = (
        await db_session.execute(text("SELECT row_to_json(e)::text FROM application_outcome_events e"))
    ).scalars().all()
    assert all("applicant.user@example.com" not in row.lower() for row in rows)
    submission_row = (
        await db_session.execute(text("SELECT row_to_json(s)::text FROM application_submissions s"))
    ).scalars().all()
    assert all("applicant.user@example.com" not in row.lower() for row in submission_row)
    assert db_session is not None

    # Uniform 202 for unmatched / ambiguous / pending / provider-mismatch drops silently.
    unmatched = await client.post(
        "/employer/v1/outcomes",
        json={
            "job_id": "job-unknown",
            "external_application_id": "ext-unknown",
            "events": [
                {
                    "event_id": "evt-unmatched",
                    "type": "viewed",
                    "occurred_at": now.isoformat(),
                }
            ],
        },
        headers=key_headers,
    )
    assert unmatched.status_code == 202
    assert unmatched.json() == {"status": "accepted", "received": 1}

    # Provider mismatch (lever submission, greenhouse integration) drops.
    mismatch = await client.post(
        "/employer/v1/outcomes",
        json={
            "job_id": job_email,
            "external_application_id": ext_corr,
            "events": [
                {
                    "event_id": "evt-provider-mismatch",
                    "type": "viewed",
                    "occurred_at": now.isoformat(),
                }
            ],
        },
        headers=key_headers,
    )
    assert mismatch.status_code == 202
    assert mismatch.json() == {"status": "accepted", "received": 1}

    # Ambiguous correlation: two submitted tracker rows match the same identifier -> drop.
    ambiguous_email = f"ambiguous-{suffix}@example.com"
    tracker_a, _ = await _seed_submission(
        db_session,
        user_id=user_id,
        platform="greenhouse",
        platform_job_id=job_ambiguous,
        external_application_id=None,
        applicant_email_hash=outcomes.hash_applicant_email(ambiguous_email),
    )
    tracker_b, _ = await _seed_submission(
        db_session,
        user_id=user_id,
        platform="greenhouse",
        platform_job_id=job_ambiguous,
        external_application_id=None,
        applicant_email_hash=outcomes.hash_applicant_email(ambiguous_email),
    )
    ambiguous = await client.post(
        "/employer/v1/outcomes",
        json={
            "job_id": job_ambiguous,
            "applicant_email": ambiguous_email,
            "events": [
                {
                    "event_id": "evt-ambiguous",
                    "type": "viewed",
                    "occurred_at": now.isoformat(),
                }
            ],
        },
        headers=key_headers,
    )
    assert ambiguous.status_code == 202
    assert ambiguous.json() == {"status": "accepted", "received": 1}
    ambiguous_count = await db_session.scalar(
        text(
            "SELECT count(*) FROM application_outcome_events "
            "WHERE application_id IN (CAST(:a AS uuid), CAST(:b AS uuid))"
        ),
        {"a": tracker_a, "b": tracker_b},
    )
    assert int(ambiguous_count or 0) == 0

    # Pending or tracker-less submissions never correlate even when identifiers match.
    pending_tracker, _ = await _seed_submission(
        db_session,
        user_id=user_id,
        platform="greenhouse",
        platform_job_id=job_pending,
        external_application_id=ext_pending,
        status="pending",
    )
    no_tracker, _ = await _seed_submission(
        db_session,
        user_id=user_id,
        platform="greenhouse",
        platform_job_id=job_no_tracker,
        external_application_id=ext_no_tracker,
        with_tracker=False,
    )
    for job_id, ext in ((job_pending, ext_pending), (job_no_tracker, ext_no_tracker)):
        dropped = await client.post(
            "/employer/v1/outcomes",
            json={
                "job_id": job_id,
                "external_application_id": ext,
                "events": [
                    {
                        "event_id": f"evt-{job_id}",
                        "type": "viewed",
                        "occurred_at": now.isoformat(),
                    }
                ],
            },
            headers=key_headers,
        )
        assert dropped.status_code == 202
        assert dropped.json() == {"status": "accepted", "received": 1}
    assert not await db_session.scalar(
        select(models.ApplicationOutcomeEvent.id).where(
            models.ApplicationOutcomeEvent.application_id == pending_tracker
        )
    )
    assert not await db_session.scalar(
        select(models.ApplicationOutcomeEvent.id).where(
            models.ApplicationOutcomeEvent.application_id == no_tracker
        )
    )

    # Revoked integration key fails auth after admin revoke.
    revoked = await client.post(
        f"/admin/employer-integrations/{integration['id']}/revoke",
        json={"reason": "Revoke for auth test"},
        headers=admin_headers,
    )
    assert revoked.status_code == 200
    after_revoke = await client.post(
        "/employer/v1/outcomes",
        json={
            "job_id": job_corr,
            "external_application_id": ext_corr,
            "events": [
                {
                    "event_id": "evt-after-revoke",
                    "type": "viewed",
                    "occurred_at": now.isoformat(),
                }
            ],
        },
        headers=key_headers,
    )
    assert after_revoke.status_code == 401
    assert submission_id


async def test_employer_integration_company_binding_blocks_cross_company_injection(
    client: AsyncClient, db_session: AsyncSession, auth_headers: dict
):
    await _set_flag(db_session, "tracker_employer_outcomes", True)
    app = await _create_app(client, auth_headers)
    user_id = app["user_id"]
    suffix = uuid.uuid4().hex
    now = datetime.now(timezone.utc)
    admin_headers = await _admin_headers(db_session)
    integration = await _create_integration(
        client, admin_headers, provider="greenhouse", company_token="acme"
    )
    key_headers = {"Authorization": f"Bearer {integration['api_key']}"}

    blocked_job = f"job-otherco-{suffix}"
    blocked_ext = f"ext-otherco-{suffix}"
    blocked_tracker, _ = await _seed_submission(
        db_session,
        user_id=user_id,
        platform="greenhouse",
        platform_job_id=blocked_job,
        external_application_id=blocked_ext,
        company_token="otherco",
    )
    blocked = await client.post(
        "/employer/v1/outcomes",
        json={
            "job_id": blocked_job,
            "external_application_id": blocked_ext,
            "events": [
                {
                    "event_id": f"evt-blocked-{suffix}",
                    "type": "rejected",
                    "occurred_at": now.isoformat(),
                }
            ],
        },
        headers=key_headers,
    )
    assert blocked.status_code == 202, blocked.text
    assert blocked.json() == {"status": "accepted", "received": 1}
    assert not await db_session.scalar(
        select(models.ApplicationOutcomeEvent.id).where(
            models.ApplicationOutcomeEvent.application_id == blocked_tracker
        )
    )

    allowed_job = f"job-acme-{suffix}"
    allowed_ext = f"ext-acme-{suffix}"
    allowed_tracker, _ = await _seed_submission(
        db_session,
        user_id=user_id,
        platform="greenhouse",
        platform_job_id=allowed_job,
        external_application_id=allowed_ext,
        company_token="acme",
    )
    allowed = await client.post(
        "/employer/v1/outcomes",
        json={
            "job_id": allowed_job,
            "external_application_id": allowed_ext,
            "events": [
                {
                    "event_id": f"evt-allowed-{suffix}",
                    "type": "viewed",
                    "occurred_at": now.isoformat(),
                }
            ],
        },
        headers=key_headers,
    )
    assert allowed.status_code == 202, allowed.text
    assert await db_session.scalar(
        select(models.ApplicationOutcomeEvent.id).where(
            models.ApplicationOutcomeEvent.application_id == allowed_tracker
        )
    )


# --------------------------------------------------------------------------- #
#  Provider response capture on one-click apply and failure preservation      #
# --------------------------------------------------------------------------- #


async def test_apply_greenhouse_and_lever_capture_correlation_without_exposing_response(
    auth_headers: dict,
):
    from app.api.application_routes import (
        GreenhouseApplyRequest,
        LeverApplyRequest,
        _serialize_submission,
        apply_greenhouse,
        apply_lever,
    )

    class FakeDb:
        def __init__(self):
            self.added = []
            self.commit = AsyncMock()
            self.flush = AsyncMock()
            self.refresh = AsyncMock()

        def add(self, obj):
            self.added.append(obj)

    async def fake_refresh(obj):
        if not getattr(obj, "created_at", None):
            obj.created_at = datetime.now(timezone.utc)

    # Greenhouse success with provider id response.
    db = FakeDb()
    db.refresh = AsyncMock(side_effect=fake_refresh)
    body = GreenhouseApplyRequest(
        job_url="https://boards.greenhouse.io/acme/jobs/999",
        resume_id=str(uuid.uuid4()),
        first_name="Jane",
        last_name="Doe",
        email="Jane.Doe@Example.com",
        phone="",
    )
    with (
        patch("app.api.application_routes._get_resume_pdf", new_callable=AsyncMock, return_value=b"%PDF"),
        patch("app.api.application_routes.greenhouse_service.get_job_details", new_callable=AsyncMock, side_effect=ValueError("preview optional")),
        patch("app.api.application_routes.greenhouse_service.submit_application", new_callable=AsyncMock, return_value={"id": 123456, "status": "applied"}),
        patch("app.api.application_routes._create_or_update_tracker", new_callable=AsyncMock, return_value=str(uuid.uuid4())),
    ):
        response = await apply_greenhouse(body, user_id=str(uuid.uuid4()), db=db)
    sub = db.added[0]
    assert sub.status == "submitted"
    assert sub.external_application_id == "123456"
    assert sub.applicant_email_hash == outcomes.hash_applicant_email("jane.doe@example.com")
    assert "external_application_id" not in response
    assert "applicant_email_hash" not in response
    serialized = _serialize_submission(sub)
    assert "external_application_id" not in serialized
    assert "applicant_email_hash" not in serialized

    # Greenhouse failure preserves existing behavior and leaves fields absent.
    db_fail = FakeDb()
    db_fail.refresh = AsyncMock(side_effect=fake_refresh)
    with (
        patch("app.api.application_routes._get_resume_pdf", new_callable=AsyncMock, return_value=b"%PDF"),
        patch("app.api.application_routes.greenhouse_service.get_job_details", new_callable=AsyncMock, side_effect=ValueError("preview optional")),
        patch("app.api.application_routes.greenhouse_service.submit_application", new_callable=AsyncMock, side_effect=ValueError("Rejected")),
    ):
        with pytest.raises(HTTPException) as exc:
            await apply_greenhouse(body, user_id=str(uuid.uuid4()), db=db_fail)
    assert exc.value.status_code == 502
    failed_sub = db_fail.added[0]
    assert failed_sub.status == "failed"
    assert failed_sub.error_message == "Greenhouse rejected the application"
    assert failed_sub.external_application_id is None
    assert failed_sub.applicant_email_hash is None

    # Lever success with applicationId response.
    lever_body = LeverApplyRequest(
        job_url="https://jobs.lever.co/acme/123e4567-e89b-12d3-a456-426614174000",
        resume_id=str(uuid.uuid4()),
        name="Jane Doe",
        email="Jane.Doe@Example.com",
        phone="",
    )
    db_lever = FakeDb()
    db_lever.refresh = AsyncMock(side_effect=fake_refresh)
    with (
        patch("app.api.application_routes._get_resume_pdf", new_callable=AsyncMock, return_value=b"%PDF"),
        patch("app.api.application_routes.lever_service.get_posting", new_callable=AsyncMock, side_effect=ValueError("preview optional")),
        patch("app.api.application_routes.lever_service.apply", new_callable=AsyncMock, return_value={"applicationId": "lev-app-42"}),
        patch("app.api.application_routes._create_or_update_tracker", new_callable=AsyncMock, return_value=str(uuid.uuid4())),
    ):
        lever_response = await apply_lever(lever_body, user_id=str(uuid.uuid4()), db=db_lever)
    lever_sub = db_lever.added[0]
    assert lever_sub.status == "submitted"
    assert lever_sub.external_application_id == "lev-app-42"
    assert lever_sub.applicant_email_hash == outcomes.hash_applicant_email("jane.doe@example.com")
    assert "external_application_id" not in lever_response
    assert "applicant_email_hash" not in lever_response

    # Lever failure preserves 502 and leaves correlation fields null.
    db_lever_fail = FakeDb()
    db_lever_fail.refresh = AsyncMock(side_effect=fake_refresh)
    with (
        patch("app.api.application_routes._get_resume_pdf", new_callable=AsyncMock, return_value=b"%PDF"),
        patch("app.api.application_routes.lever_service.get_posting", new_callable=AsyncMock, side_effect=ValueError("preview optional")),
        patch("app.api.application_routes.lever_service.apply", new_callable=AsyncMock, side_effect=ValueError("Rejected")),
    ):
        with pytest.raises(HTTPException) as lever_exc:
            await apply_lever(lever_body, user_id=str(uuid.uuid4()), db=db_lever_fail)
    assert lever_exc.value.status_code == 502
    assert db_lever_fail.added[0].status == "failed"
    assert db_lever_fail.added[0].external_application_id is None
    assert db_lever_fail.added[0].applicant_email_hash is None
    assert auth_headers is not None


def test_extract_external_application_id_is_bounded_opaque():
    assert outcomes.extract_external_application_id({"id": 42}, "greenhouse") == "42"
    assert outcomes.extract_external_application_id({"applicationId": "abc_123"}, "lever") == "abc_123"
    assert outcomes.extract_external_application_id({"data": {"application_id": "nested-1"}}) == "nested-1"
    assert outcomes.extract_external_application_id({"id": "bad value with spaces"}) is None
    assert outcomes.extract_external_application_id({"id": "x" * 129}) is None
    assert outcomes.extract_external_application_id({"id": True}) is None
    assert outcomes.extract_external_application_id(None) is None


def test_email_hash_normalizes_and_never_returns_raw_email(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.services.application_outcome_service.settings.APPLICATION_OUTCOME_MATCH_KEY", "unit-test-key")
    first = outcomes.hash_applicant_email("  Person@Example.COM ")
    second = outcomes.hash_applicant_email("person@example.com")
    assert first == second
    assert len(first) == 64
    assert "person" not in first and "@" not in first
    with pytest.raises(outcomes.OutcomeValidationError):
        outcomes.hash_applicant_email("not-an-email")
    # Dedicated key changes the digest compared with fallback derivation.
    monkeypatch.setattr("app.services.application_outcome_service.settings.APPLICATION_OUTCOME_MATCH_KEY", "")
    fallback = outcomes.hash_applicant_email("person@example.com")
    assert fallback != first


# --------------------------------------------------------------------------- #
#  Migration / model shape                                                    #
# --------------------------------------------------------------------------- #


def _load_migration():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0125_application_outcome_signals.py"
    spec = importlib.util.spec_from_file_location("application_outcome_migration_0125", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_0125_chain_tables_indexes_columns_and_disabled_seeds():
    migration = _load_migration()
    assert migration.revision == "0125_application_outcome_signals"
    assert migration.down_revision == "0124_campaign_cost_reporting"

    created_tables: list[str] = []
    created_indexes: list[tuple[str, str, bool]] = []
    added_columns: list[tuple[str, str]] = []
    executed_sql: list[str] = []
    dropped: list[tuple[str, str]] = []

    class FakeOp:
        def create_table(self, name, *args, **kwargs):
            created_tables.append(name)
            self.tables = getattr(self, "tables", {})
            self.tables[name] = {
                "columns": {getattr(col, "name", str(col)) for col in args},
                "constraints": {
                    getattr(c, "name", None)
                    for c in args
                    if c.__class__.__name__ in {"CheckConstraint", "UniqueConstraint", "ForeignKeyConstraint"}
                },
            }

        def create_index(self, name, table, columns, **kwargs):
            created_indexes.append((name, table, bool(kwargs.get("unique"))))

        def add_column(self, table, column):
            added_columns.append((table, column.name))

        def execute(self, statement):
            executed_sql.append(str(statement))

        def drop_index(self, name, table_name):
            dropped.append(("index", name))

        def drop_table(self, name):
            dropped.append(("table", name))

        def drop_column(self, table, column):
            dropped.append(("column", f"{table}.{column}"))

    migration.op = FakeOp()
    migration.upgrade()
    assert created_tables == [
        "employer_integrations",
        "application_outcome_events",
        "application_candidate_signals",
    ]
    assert "company_token" in migration.op.tables["employer_integrations"]["columns"]
    assert (
        "ck_employer_integrations_company_token"
        in migration.op.tables["employer_integrations"]["constraints"]
    )
    index_names = {name for name, _, _ in created_indexes}
    assert {
        "idx_employer_integrations_active_provider",
        "idx_application_outcome_events_app_occurred",
        "idx_application_outcome_events_user_source",
        "idx_application_outcome_events_integration",
        "idx_application_candidate_signals_user",
        "idx_application_submissions_external_application_id",
        "idx_application_submissions_applicant_email_hash",
    } <= index_names
    assert ("application_submissions", "external_application_id") in added_columns
    assert ("application_submissions", "applicant_email_hash") in added_columns
    seed_sql = "\n".join(executed_sql)
    for key in APPLICATION_OUTCOME_FLAGS:
        assert key in seed_sql
    assert "false" in seed_sql.lower()
    assert "ON CONFLICT (key) DO NOTHING" in seed_sql

    migration.downgrade()
    dropped_set = set(dropped)
    assert ("table", "employer_integrations") in dropped_set
    assert ("table", "application_outcome_events") in dropped_set
    assert ("table", "application_candidate_signals") in dropped_set
    assert ("column", "application_submissions.external_application_id") in dropped_set
    assert ("column", "application_submissions.applicant_email_hash") in dropped_set


def test_models_declare_migration_columns_constraints_and_indexes():
    events = models.ApplicationOutcomeEvent.__table__
    assert {
        "id", "application_id", "user_id", "source", "event", "reason_code", "note",
        "occurred_at", "received_at", "employer_integration_id", "external_event_id",
    } <= set(events.c.keys())
    event_constraints = {c.name for c in events.constraints}
    assert {
        "ck_application_outcome_events_source",
        "ck_application_outcome_events_event",
        "ck_application_outcome_events_reason_code",
        "ck_application_outcome_events_note",
        "ck_application_outcome_events_source_fields",
        "uq_application_outcome_events_integration_external",
    } <= event_constraints
    assert {idx.name for idx in events.indexes} >= {
        "idx_application_outcome_events_app_occurred",
        "idx_application_outcome_events_user_source",
        "idx_application_outcome_events_integration",
    }

    signals = models.ApplicationCandidateSignal.__table__
    assert {"application_id", "user_id", "priority", "visible_to_employer", "share_token", "share_token_created_at"} <= set(signals.c.keys())
    signal_constraints = {c.name for c in signals.constraints}
    assert {
        "ck_application_candidate_signals_visible_requires_priority",
        "ck_application_candidate_signals_token_requires_visible",
        "uq_application_candidate_signals_share_token",
    } <= signal_constraints

    integrations = models.EmployerIntegration.__table__
    assert {"id", "name", "provider", "company_token", "key_prefix", "key_hash", "is_active", "created_by", "last_used_at", "request_count"} <= set(integrations.c.keys())
    assert {"uq_employer_integrations_key_hash", "ck_employer_integrations_company_token"} <= {c.name for c in integrations.constraints}

    submissions = models.ApplicationSubmission.__table__
    assert {"external_application_id", "applicant_email_hash"} <= set(submissions.c.keys())
    assert {
        "idx_application_submissions_external_application_id",
        "idx_application_submissions_applicant_email_hash",
    } <= {idx.name for idx in submissions.indexes}
