"""Lifecycle-only PostHog CDP exports and privacy propagation (#2172).

No live PostHog requests are made. HTTP is mocked and DB tests clean up their
own outbox rows.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import admin_posthog_controls_routes as admin_posthog_routes
from app.core.config import settings
from app.database import models
from app.services import admin_alert_service
from app.services import posthog_admin_service as admin_posthog
from app.services import posthog_cdp_service as cdp
from app.services.posthog_service import posthog_service

SECRET_ADMIN = "test-cdp-broad-admin-key-placeholder"
SECRET_PRIVACY = "test-cdp-dedicated-privacy-key-placeholder"
VALID_DEST = "11111111-1111-4111-8111-111111111111"
OTHER_DEST = "22222222-2222-4222-8222-222222222222"

EXPECTED_LIFECYCLE = {
    "backend_signup": {"provider", "surface"},
    "backend_checkout_created": {"plan_key", "billing_period", "surface", "provider"},
    "backend_checkout_failed": {
        "plan_key",
        "billing_period",
        "surface",
        "provider",
        "failure_code",
    },
    "backend_payment_succeeded": {"plan_key", "amount", "currency", "provider", "surface"},
    "backend_subscription_status_changed": {
        "plan_key",
        "status",
        "provider",
        "surface",
    },
    "backend_refund_status_changed": {
        "status",
        "amount",
        "currency",
        "provider",
        "surface",
    },
    "backend_account_deletion_requested": set(),
    "backend_account_deletion_completed": set(),
}


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: Any = None, body: str | None = None):
        self.status_code = status_code
        if body is not None:
            self._body = body.encode("utf-8")
        else:
            self._body = json.dumps(payload if payload is not None else {}).encode("utf-8")

    async def aiter_bytes(self):
        yield self._body


class _FakeStream:
    def __init__(self, response: _FakeResponse):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *exc_info):
        return False


class _FakeHttp:
    calls: list[dict[str, Any]] = []
    responses: list[_FakeResponse] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    def stream(self, method, url, **kwargs):
        self.__class__.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(kwargs.get("headers") or {}),
                "params": kwargs.get("params"),
                "json": kwargs.get("json"),
            }
        )
        response = self.__class__.responses.pop(0)
        return _FakeStream(response)


@pytest.fixture(autouse=True)
def _reset_fake_http(monkeypatch):
    _FakeHttp.calls = []
    _FakeHttp.responses = []
    monkeypatch.setattr(admin_posthog.httpx, "AsyncClient", _FakeHttp)
    yield
    _FakeHttp.calls = []
    _FakeHttp.responses = []


@pytest.fixture
def cdp_configured(monkeypatch):
    monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", SECRET_ADMIN)
    monkeypatch.setattr(settings, "POSTHOG_PRIVACY_API_KEY", SECRET_PRIVACY)
    monkeypatch.setattr(settings, "POSTHOG_PROJECT_ID", "756020")
    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "https://us.posthog.com")
    monkeypatch.setattr(settings, "POSTHOG_HOST", "https://us.i.posthog.com")
    monkeypatch.setattr(settings, "POSTHOG_QUERY_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(settings, "POSTHOG_QUERY_MAX_RESPONSE_BYTES", 64 * 1024)
    monkeypatch.setattr(settings, "POSTHOG_CDP_ENABLED", True)
    monkeypatch.setattr(settings, "POSTHOG_CDP_APPROVED_DESTINATION_IDS", VALID_DEST)
    return monkeypatch


def _load_migration():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0127_cdp_export_propagation.py"
    spec = importlib.util.spec_from_file_location("test_migration_0127", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _create_user(
    db: AsyncSession, *, role: str = "user", verified: bool = True
) -> tuple[str, str, dict[str, str]]:
    user_id = str(uuid.uuid4())
    email = f"test_cdp_{user_id.replace('-', '')}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, created_at, updated_at) "
            "VALUES (:id, :email, 'CDP User', :role, :verified, 'free', 'active', false, :now, :now)"
        ),
        {
            "id": user_id,
            "email": email,
            "role": role,
            "verified": verified,
            "now": datetime.now(timezone.utc),
        },
    )
    token = f"test_sess_cdp_{uuid.uuid4().hex}"
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token, "createdAt") '
            "VALUES (:id, :uid, :exp, :tok, :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(timezone.utc) + timedelta(days=1),
            "tok": token,
            "created": datetime.now(timezone.utc),
        },
    )
    await db.commit()
    return user_id, email, {"Authorization": f"Bearer {token}"}


async def _cleanup_jobs(db: AsyncSession, subject_ids: list[str]) -> None:
    for subject_id in subject_ids:
        digest_ids = []
        for action in cdp.CDP_ACTIONS:
            try:
                digest_ids.append(cdp.subject_digest(action, subject_id))
            except cdp.CDPInvalidSubject:
                continue
        if digest_ids:
            await db.execute(
                text(
                    "DELETE FROM posthog_propagation_jobs WHERE subject_digest = ANY(:digests)"
                ),
                {"digests": digest_ids},
            )
        await db.execute(
            text("DELETE FROM posthog_propagation_jobs WHERE subject_id = CAST(:uid AS uuid)"),
            {"uid": subject_id},
        )
    await db.commit()


def test_cdp_config_parses_approved_uuid_allowlist_and_hides_key(monkeypatch):
    monkeypatch.setattr(
        settings,
        "POSTHOG_CDP_APPROVED_DESTINATION_IDS",
        f"{VALID_DEST}, {VALID_DEST.upper()}, {OTHER_DEST}",
    )
    approved, valid, error = cdp.parse_approved_destination_ids(
        settings.POSTHOG_CDP_APPROVED_DESTINATION_IDS
    )
    assert valid is True and error is None
    assert approved == (VALID_DEST, OTHER_DEST)
    assert cdp.parse_approved_destination_ids("")[1] is True
    for bad in ("not-a-uuid", f"{VALID_DEST},bad", f"{VALID_DEST},,", "\x00"):
        approved, valid, error = cdp.parse_approved_destination_ids(bad)
        assert approved == ()
        assert valid is False and error
    monkeypatch.setattr(
        settings,
        "POSTHOG_CDP_APPROVED_DESTINATION_IDS",
        ",".join(str(uuid.uuid4()) for _ in range(cdp.MAX_APPROVED_DESTINATIONS + 1)),
    )
    assert cdp.parse_approved_destination_ids(settings.POSTHOG_CDP_APPROVED_DESTINATION_IDS)[1] is False

    monkeypatch.setattr(settings, "POSTHOG_PRIVACY_API_KEY", SECRET_PRIVACY)
    assert SECRET_PRIVACY not in repr(settings)
    assert settings.model_fields["POSTHOG_PRIVACY_API_KEY"].repr is False


def test_cdp_lifecycle_allowlist_and_sanitizer(monkeypatch):
    assert set(cdp.CDP_LIFECYCLE_EVENTS) == set(EXPECTED_LIFECYCLE)
    for event, props in EXPECTED_LIFECYCLE.items():
        assert set(cdp.CDP_LIFECYCLE_EVENTS[event]) == props

    safe = cdp.sanitize_cdp_lifecycle_properties(
        "backend_payment_succeeded",
        {
            "plan_key": "pro",
            "amount": 49900,
            "currency": "INR",
            "provider": "dodo",
            "surface": "billing",
            "email": "person@example.com",
            "name": "Person",
            "nested": {"x": 1},
            "list": ["x"],
            "user_id": "uuid",
            "extra": "drop",
            "amount_flag": True,
        },
    )
    assert safe == {
        "plan_key": "pro",
        "amount": 49900,
        "currency": "INR",
        "provider": "dodo",
        "surface": "billing",
    }
    assert cdp.sanitize_cdp_lifecycle_properties("not_an_event", {"plan_key": "pro"}) == {}
    assert cdp.sanitize_cdp_lifecycle_properties(
        "backend_checkout_failed",
        {
            "plan_key": "pro",
            "failure_code": "person@example.com",
            "provider": "phx_secret_token_value",
            "surface": "bad\nvalue",
            "billing_period": {"nested": True},
        },
    ) == {"plan_key": "pro"}
    assert cdp.sanitize_cdp_lifecycle_properties(
        "backend_account_deletion_completed",
        {"email": "person@example.com", "status": "completed"},
    ) == {}

    captured: list[tuple[str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        posthog_service,
        "capture",
        lambda distinct_id, event, properties=None, groups=None: captured.append(
            (distinct_id, event, dict(properties or {}))
        ),
    )
    assert cdp.emit_cdp_lifecycle_event("user-1", "backend_signup", {"provider": "google"})
    assert cdp.emit_cdp_lifecycle_event("user-1", "attacker_event", {"x": 1}) is False
    assert captured == [("user-1", "backend_signup", {"provider": "google"})]


def test_cdp_taxonomy_docs_and_writers_contract():
    root = Path(__file__).resolve().parents[2]
    docs = (root / "docs/POSTHOG.md").read_text(encoding="utf-8")
    taxonomy = docs[docs.index("### Static lifecycle allowlist") :]
    for event, props in EXPECTED_LIFECYCLE.items():
        assert event in taxonomy
        for prop in props:
            assert prop in taxonomy
    for relative, needle in (
        ("backend/app/services/payment_service.py", "emit_cdp_lifecycle_event"),
        ("backend/app/services/signup_funnel_service.py", "emit_cdp_lifecycle_event"),
        ("backend/app/services/gdpr_service.py", "backend_account_deletion_requested"),
        ("backend/app/services/gdpr_service.py", "backend_account_deletion_completed"),
    ):
        source = (root / relative).read_text(encoding="utf-8")
        assert needle in source
    assert "operator-only" in docs.lower()
    assert "cdp_opt_out" in docs
    assert "person:read" in docs and "person:write" in docs
    assert "destination-side" in docs.lower()
    assert "posthog.cdp_propagation" in docs


def test_cdp_migration_and_model_contract():
    migration = _load_migration()
    assert migration.revision == "0127_cdp_export_propagation"
    assert migration.down_revision == "0126_legal_cases_and_exports"
    columns = {column.name for column in models.PosthogPropagationJob.__table__.columns}
    assert {
        "id",
        "action",
        "subject_digest",
        "subject_id",
        "status",
        "attempts",
        "last_error_code",
        "requested_by",
        "next_attempt_at",
        "created_at",
        "updated_at",
        "completed_at",
    } <= columns
    assert not ({"email", "name", "content", "payload", "token", "secret"} & columns)
    source = (
        Path(__file__).parents[1] / "alembic/versions/0127_cdp_export_propagation.py"
    ).read_text(encoding="utf-8")
    assert "uq_posthog_propagation_jobs_action_subject_digest" in source
    assert "ck_posthog_propagation_jobs_action" in source
    assert "ck_posthog_propagation_jobs_status" in source


@pytest.mark.asyncio
async def test_process_opt_out_sets_property_with_privacy_key_and_handles_missing(
    cdp_configured,
):
    uid = str(uuid.uuid4())
    _FakeHttp.responses = [
        _FakeResponse(200, {"results": [{"id": 42, "uuid": str(uuid.uuid4())}]}),
        _FakeResponse(200, {}),
    ]
    result = await cdp.process_opt_out(uid)
    assert result["status"] == "ok"
    assert result["property_set"] is True
    assert result["property"] == "cdp_opt_out"
    assert len(_FakeHttp.calls) == 2
    first, second = _FakeHttp.calls
    assert first["method"] == "GET"
    assert first["url"] == "https://us.posthog.com/api/projects/756020/persons/"
    assert first["params"] == {"distinct_id": uid, "limit": 5}
    assert first["headers"]["Authorization"] == f"Bearer {SECRET_PRIVACY}"
    assert SECRET_ADMIN not in json.dumps(first["headers"])
    assert second["method"] == "POST"
    assert second["url"] == "https://us.posthog.com/api/projects/756020/persons/42/update_property/"
    assert second["json"] == {"key": "cdp_opt_out", "value": True}
    assert second["headers"]["Authorization"] == f"Bearer {SECRET_PRIVACY}"

    _FakeHttp.calls = []
    _FakeHttp.responses = [_FakeResponse(200, {"results": []})]
    missing = await cdp.process_opt_out(uid)
    assert missing["status"] == "ok"
    assert missing["person_found"] is False
    assert missing["property_set"] is False
    assert len(_FakeHttp.calls) == 1

    _FakeHttp.calls = []
    _FakeHttp.responses = []
    cdp_configured.setattr(settings, "POSTHOG_PRIVACY_API_KEY", "")
    with pytest.raises(cdp.CDPNotConfigured) as exc:
        await cdp.process_opt_out(uid)
    assert exc.value.code == "not_configured"
    assert _FakeHttp.calls == []


@pytest.mark.asyncio
async def test_process_deletion_uses_bulk_delete_and_projects_bounded_counts(cdp_configured):
    uid = str(uuid.uuid4())
    _FakeHttp.responses = [
        _FakeResponse(
            202,
            {
                "persons_found": 1,
                "persons_deleted": 0,
                "persons_queued_for_deletion": 1,
                "events_queued_for_deletion": True,
                "recordings_queued_for_deletion": True,
                "deletion_errors": [{"error": "secret upstream detail"}],
                "email": "person@example.com",
            },
        )
    ]
    result = await cdp.process_deletion(uid)
    assert result == {
        "status": "accepted",
        "code": "accepted",
        "action": "deletion",
        "persons_found": 1,
        "persons_deleted": 0,
        "persons_queued_for_deletion": 1,
        "events_queued_for_deletion": True,
        "recordings_queued_for_deletion": True,
    }
    call = _FakeHttp.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://us.posthog.com/api/projects/756020/persons/bulk_delete/"
    assert call["json"] == {
        "distinct_ids": [uid],
        "delete_events": True,
        "delete_recordings": True,
    }
    assert call["headers"]["Authorization"] == f"Bearer {SECRET_PRIVACY}"
    serialized = json.dumps(result)
    assert "secret upstream detail" not in serialized
    assert "person@example.com" not in serialized

    _FakeHttp.responses = [_FakeResponse(500, body='{"detail":"raw secret body"}')]
    with pytest.raises(admin_posthog.PostHogUpstreamError) as exc:
        await cdp.process_deletion(uid)
    assert exc.value.code == "upstream_error"
    assert "raw secret body" not in str(exc.value)


@pytest.mark.asyncio
async def test_enqueue_is_idempotent_and_worker_retries_then_completes(
    db_session: AsyncSession, monkeypatch, cdp_configured
):
    uid = str(uuid.uuid4())
    try:
        first = await cdp.enqueue_opt_out_job(
            db_session, user_id=uid, requested_by="account_self", commit=True
        )
        second = await cdp.enqueue_opt_out_job(
            db_session, user_id=uid, requested_by="account_self", commit=True
        )
        assert first.id == second.id
        assert first.subject_digest == hashlib.sha256(
            f"latexy.cdp.v1:opt_out:{uid}".encode()
        ).hexdigest()
        assert uid not in first.subject_digest
        count = await db_session.scalar(
            text(
                "SELECT count(*) FROM posthog_propagation_jobs "
                "WHERE action = 'opt_out' AND subject_digest = :digest"
            ),
            {"digest": first.subject_digest},
        )
        assert int(count or 0) == 1

        async def fail_job(_uid):
            raise admin_posthog.PostHogUpstreamError()

        monkeypatch.setattr(cdp, "process_opt_out", fail_job)
        now = datetime.now(timezone.utc) + timedelta(seconds=1)
        summary = await cdp.process_due_jobs(db_session, now=now, limit=100)
        assert summary["retried"] >= 1
        row = await db_session.scalar(
            select(models.PosthogPropagationJob).where(models.PosthogPropagationJob.id == first.id)
        )
        assert row is not None
        assert row.status == "pending"
        assert row.attempts == 1
        assert row.last_error_code == "upstream_error"
        assert row.next_attempt_at > now

        row.attempts = cdp.MAX_ATTEMPTS - 1
        await db_session.commit()
        summary = await cdp.process_due_jobs(
            db_session, now=now + timedelta(seconds=cdp.MAX_BACKOFF_SECONDS + 10), limit=100
        )
        assert summary["failed"] >= 1
        await db_session.refresh(row)
        assert row.status == "failed"
        assert row.attempts == cdp.MAX_ATTEMPTS
        assert row.last_error_code == "upstream_error"

        deletion_job = await cdp.enqueue_deletion_job(
            db_session, user_id=uid, requested_by="admin-1", commit=True
        )
        async def ok_deletion(_uid):
            return {"status": "accepted", "code": "accepted"}

        monkeypatch.setattr(cdp, "process_deletion", ok_deletion)
        summary = await cdp.process_due_jobs(
            db_session, now=datetime.now(timezone.utc) + timedelta(seconds=2), limit=100
        )
        assert summary["completed"] >= 1
        await db_session.refresh(deletion_job)
        assert deletion_job.status == "completed"
        assert deletion_job.attempts == 1
        assert deletion_job.completed_at is not None
        status = cdp.safe_job_status(deletion_job)
        assert "subject_digest" not in status and uid not in json.dumps(status)
    finally:
        await _cleanup_jobs(db_session, [uid])


@pytest.mark.asyncio
async def test_worker_defers_jobs_without_spending_attempts_while_cdp_disabled(
    db_session: AsyncSession, monkeypatch
):
    uid = str(uuid.uuid4())
    try:
        monkeypatch.setattr(settings, "POSTHOG_CDP_ENABLED", False)
        job = await cdp.enqueue_deletion_job(db_session, user_id=uid, commit=True)
        summary = await cdp.process_due_jobs(
            db_session, now=datetime.now(timezone.utc) + timedelta(seconds=1), limit=100
        )
        assert summary == {"processed": 0, "completed": 0, "retried": 0, "failed": 0}
        await db_session.refresh(job)
        assert job.status == "pending"
        assert job.attempts == 0
        assert job.last_error_code is None
    finally:
        await _cleanup_jobs(db_session, [uid])


@pytest.mark.asyncio
async def test_reenqueue_resets_failed_and_completed_opt_out_jobs(db_session: AsyncSession):
    failed_uid = str(uuid.uuid4())
    opt_out_uid = str(uuid.uuid4())
    deletion_uid = str(uuid.uuid4())
    try:
        failed = await cdp.enqueue_deletion_job(db_session, user_id=failed_uid, commit=True)
        failed.status = "failed"
        failed.attempts = cdp.MAX_ATTEMPTS
        failed.last_error_code = "upstream_error"
        failed.completed_at = datetime.now(timezone.utc)
        await db_session.commit()
        retry_failed = await cdp.enqueue_deletion_job(db_session, user_id=failed_uid, commit=True)
        await db_session.refresh(retry_failed)
        assert retry_failed.id == failed.id
        assert retry_failed.status == "pending"
        assert retry_failed.attempts == 0
        assert retry_failed.last_error_code is None
        assert retry_failed.completed_at is None

        completed_opt_out = await cdp.enqueue_opt_out_job(
            db_session, user_id=opt_out_uid, commit=True
        )
        completed_opt_out.status = "completed"
        completed_opt_out.attempts = 1
        completed_opt_out.completed_at = datetime.now(timezone.utc)
        await db_session.commit()
        requeued = await cdp.enqueue_opt_out_job(db_session, user_id=opt_out_uid, commit=True)
        await db_session.refresh(requeued)
        assert requeued.id == completed_opt_out.id
        assert requeued.status == "pending"
        assert requeued.attempts == 0
        assert requeued.completed_at is None

        # Completed deletion stays terminal even if a caller re-enqueues it.
        completed_deletion = await cdp.enqueue_deletion_job(
            db_session, user_id=deletion_uid, commit=True
        )
        completed_deletion.status = "completed"
        completed_deletion.attempts = 1
        completed_deletion.completed_at = datetime.now(timezone.utc)
        await db_session.commit()
        again = await cdp.enqueue_deletion_job(db_session, user_id=deletion_uid, commit=True)
        await db_session.refresh(again)
        assert again.id == completed_deletion.id
        assert again.status == "completed"
    finally:
        await _cleanup_jobs(db_session, [failed_uid, opt_out_uid, deletion_uid])


@pytest.mark.asyncio
async def test_worker_resets_stale_processing_and_alert_rule_is_pii_free(
    db_session: AsyncSession, monkeypatch, cdp_configured
):
    uid = str(uuid.uuid4())
    try:
        job = await cdp.enqueue_deletion_job(db_session, user_id=uid, commit=True)
        job.status = "processing"
        job.attempts = 1
        job.updated_at = datetime.now(timezone.utc) - timedelta(minutes=30)
        await db_session.commit()

        async def ok_deletion(_uid):
            return {"status": "accepted", "code": "accepted"}

        monkeypatch.setattr(cdp, "process_deletion", ok_deletion)
        await cdp.process_due_jobs(db_session, now=datetime.now(timezone.utc), limit=100)
        await db_session.refresh(job)
        assert job.status == "completed"
        assert job.attempts == 2

        failed_uid = str(uuid.uuid4())
        failed = await cdp.enqueue_deletion_job(db_session, user_id=failed_uid, commit=True)
        failed.status = "failed"
        failed.attempts = cdp.MAX_ATTEMPTS
        failed.last_error_code = "upstream_error"
        await db_session.commit()
        signals = await admin_alert_service.collect_signals(
            db_session, datetime.now(timezone.utc)
        )
        signal = next(
            (item for item in signals if item["dedupe_key"] == "posthog.cdp_propagation"),
            None,
        )
        assert signal is not None
        assert signal["payload"]["failed_count"] >= 1
        assert signal["payload"]["count"] >= 1
        serialized = json.dumps(signal)
        assert failed_uid not in serialized
        assert failed.subject_digest not in serialized
        await _cleanup_jobs(db_session, [failed_uid])
    finally:
        await _cleanup_jobs(db_session, [uid])


@pytest.mark.asyncio
async def test_authenticated_opt_out_endpoint_is_idempotent_and_pii_free(
    client: AsyncClient, db_session: AsyncSession
):
    uid, email, headers = await _create_user(db_session)
    try:
        anon = await client.post("/account/privacy/analytics-opt-out")
        assert anon.status_code == 401
        first = await client.post("/account/privacy/analytics-opt-out", headers=headers)
        assert first.status_code == 202, first.text
        assert first.json() == {"status": "accepted", "action": "opt_out", "queued": True}
        assert uid not in first.text and email not in first.text
        assert first.headers.get("cache-control") == "no-store"
        second = await client.post("/account/privacy/analytics-opt-out", headers=headers)
        assert second.status_code == 202
        assert second.json() == first.json()
        count = await db_session.scalar(
            text(
                "SELECT count(*) FROM posthog_propagation_jobs "
                "WHERE action = 'opt_out' AND subject_id = CAST(:uid AS uuid)"
            ),
            {"uid": uid},
        )
        assert int(count or 0) == 1
    finally:
        await _cleanup_jobs(db_session, [uid])


@pytest.mark.asyncio
async def test_gdpr_execution_enqueues_deletion_after_completion_and_emits_once(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    captured: list[tuple[str, str, dict[str, Any]]] = []

    def fake_capture(distinct_id, event, properties=None, groups=None):
        captured.append((str(distinct_id), event, dict(properties or {})))

    monkeypatch.setattr(posthog_service, "capture", fake_capture)
    uid, _email, user_headers = await _create_user(db_session)
    _admin_id, _admin_email, admin_headers = await _create_user(db_session, role="admin")
    try:
        requested = await client.post(
            "/account/gdpr/deletion",
            json={"confirmation": "DELETE MY ACCOUNT"},
            headers=user_headers,
        )
        assert requested.status_code == 202, requested.text
        assert requested.json()["created"] is True
        request_id = requested.json()["request"]["id"]
        requested_events = [e for e in captured if e[1] == "backend_account_deletion_requested"]
        assert len(requested_events) == 1
        assert requested_events[0][2] == {}

        approved = await client.post(
            f"/admin/gdpr/requests/{request_id}/review",
            json={"decision": "approved", "note": "Approved for propagation test"},
            headers=admin_headers,
        )
        assert approved.status_code == 200, approved.text
        executed = await client.post(
            f"/admin/gdpr/requests/{request_id}/execute",
            json={"note": "Execute propagation test"},
            headers=admin_headers,
        )
        assert executed.status_code == 200, executed.text
        body = executed.json()
        assert body["status"] == "completed"
        propagation = body["posthog_propagation"]
        assert propagation["action"] == "deletion"
        assert propagation["queued"] is True
        assert propagation["status"] == "pending"
        assert propagation["attempts"] == 0
        assert uid not in json.dumps(propagation)
        assert "subject_digest" not in json.dumps(propagation)
        assert propagation.get("id") is None

        completed_events = [e for e in captured if e[1] == "backend_account_deletion_completed"]
        assert len(completed_events) == 1
        assert completed_events[0][2] == {}
        row = await cdp.get_job_for_subject(db_session, action="deletion", user_id=uid)
        assert row is not None
        assert row.status == "pending"

        replay = await client.post(
            f"/admin/gdpr/requests/{request_id}/execute",
            json={"note": "Replay"},
            headers=admin_headers,
        )
        assert replay.status_code == 200
        assert len(
            [e for e in captured if e[1] == "backend_account_deletion_completed"]
        ) == 1
        count = await db_session.scalar(
            text(
                "SELECT count(*) FROM posthog_propagation_jobs "
                "WHERE action = 'deletion' AND subject_id = CAST(:uid AS uuid)"
            ),
            {"uid": uid},
        )
        assert int(count or 0) == 1
        listing = await client.get(
            "/admin/gdpr/requests",
            params={"request_type": "deletion"},
            headers=admin_headers,
        )
        assert listing.status_code == 200
        item = next(row for row in listing.json()["items"] if row["id"] == request_id)
        assert item["posthog_propagation"]["action"] == "deletion"
        assert item["posthog_propagation"]["queued"] is True
        assert uid not in json.dumps(item["posthog_propagation"])
    finally:
        await _cleanup_jobs(db_session, [uid])


@pytest.mark.asyncio
async def test_admin_cdp_status_projects_destinations_metrics_and_queue_without_secrets(
    client: AsyncClient,
    db_session: AsyncSession,
    cdp_configured,
):
    admin_id, admin_email, admin_headers = await _create_user(db_session, role="admin")
    _uid, _email, user_headers = await _create_user(db_session)
    queue_subject = str(uuid.uuid4())
    try:
        job = await cdp.enqueue_opt_out_job(db_session, user_id=queue_subject, commit=True)
        _FakeHttp.responses = [
            _FakeResponse(
                200,
                {
                    "results": [
                        {
                            "id": VALID_DEST,
                            "type": "destination",
                            "name": "Warehouse destination",
                            "enabled": True,
                            "updated_at": "2026-12-02T00:00:00Z",
                            "inputs": {"url": "https://hooks.example/secret", "token": "shh"},
                            "filters": {"events": ["*"]},
                        },
                        {
                            "id": OTHER_DEST,
                            "type": "destination",
                            "name": "Unapproved destination",
                            "enabled": False,
                            "updated_at": "2026-12-02T00:00:00Z",
                            "inputs": {"secret": "supersecretinput"},
                        },
                        {
                            "id": str(uuid.uuid4()),
                            "type": "transformation",
                            "name": "Not a destination",
                            "enabled": True,
                        },
                    ]
                },
            ),
            _FakeResponse(
                200,
                {
                    "labels": ["2026-12-01"],
                    "series": [
                        {"name": "succeeded", "values": [3, 4]},
                        {"name": "failed", "values": [1, 0]},
                        {"name": "filtered", "values": [2]},
                    ],
                },
            ),
            _FakeResponse(404, {"detail": "no metrics"}),
        ]
        forbidden = await client.get("/admin/posthog/cdp/status", headers=user_headers)
        assert forbidden.status_code == 403

        response = await client.get("/admin/posthog/cdp/status", headers=admin_headers)
        assert response.status_code == 200, response.text
        assert response.headers.get("cache-control") == "no-store"
        body = response.json()
        assert body["status"] == "configured"
        assert body["enabled"] is True
        assert body["configured"] is True
        assert body["privacy_api_key_configured"] is True
        assert body["approved_destination_ids"] == [VALID_DEST]
        assert body["destinations_status"] == "ok"
        assert body["fallback_url"] == (
            "https://us.posthog.com/project/756020/pipeline/destinations"
        )
        destinations = {item["id"]: item for item in body["destinations"]}
        assert set(destinations) == {VALID_DEST, OTHER_DEST}
        assert destinations[VALID_DEST]["approved"] is True
        assert destinations[OTHER_DEST]["approved"] is False
        assert destinations[VALID_DEST]["enabled"] is True
        assert destinations[OTHER_DEST]["enabled"] is False
        assert destinations[VALID_DEST]["delivery"]["status"] == "ok"
        assert destinations[VALID_DEST]["delivery"]["series"] == [
            {"name": "succeeded", "points": 2, "total": 7, "last": 4},
            {"name": "failed", "points": 2, "total": 1, "last": 0},
            {"name": "filtered", "points": 1, "total": 2, "last": 2},
        ]
        assert destinations[VALID_DEST]["delivery"]["succeeded"] == 7
        assert destinations[VALID_DEST]["delivery"]["failed"] == 1
        assert destinations[VALID_DEST]["delivery"]["filtered"] == 2
        assert destinations[OTHER_DEST]["delivery"]["status"] == "unknown"
        assert destinations[OTHER_DEST]["delivery"]["failed"] is None
        metrics_call = [
            call for call in _FakeHttp.calls if call["url"].endswith("/metrics/")
        ][0]
        assert metrics_call["params"]["breakdown_by"] == "name"
        assert set(destinations[VALID_DEST]) == {
            "id",
            "name",
            "type",
            "enabled",
            "approved",
            "updated_at",
            "delivery",
        }
        assert body["queue"]["pending"] >= 1
        assert body["queue"]["total"] >= 1
        events = {entry["event"]: entry["properties"] for entry in body["lifecycle_events"]}
        for event, props in EXPECTED_LIFECYCLE.items():
            assert set(events[event]) == props
        serialized = response.text
        for forbidden_text in (
            SECRET_ADMIN,
            SECRET_PRIVACY,
            "hooks.example",
            "inputs",
            "filters",
            "supersecretinput",
            "shh",
            queue_subject,
            job.subject_digest,
            admin_email,
        ):
            assert forbidden_text not in serialized
        audit = (
            await db_session.execute(
                select(models.AdminAuditLog).where(
                    models.AdminAuditLog.action == "admin.posthog.cdp.status",
                    models.AdminAuditLog.actor_user_id == admin_id,
                )
            )
        ).scalars().all()
        assert audit
        assert audit[-1].event_metadata["outcome"] == "ok"
        assert SECRET_ADMIN not in json.dumps(audit[-1].event_metadata)
        assert SECRET_PRIVACY not in json.dumps(audit[-1].event_metadata)

        async def fail_upstream():
            return {
                "destinations_status": "error",
                "destinations_error_code": "upstream_error",
                "destinations": [],
                "approved_destination_count": 1,
                "fallback_url": None,
            }

        cdp_configured.setattr(cdp, "fetch_destination_status", fail_upstream)
        degraded = await client.get("/admin/posthog/cdp/status", headers=admin_headers)
        assert degraded.status_code == 200
        assert degraded.json()["destinations_status"] == "error"
        assert "secret upstream" not in degraded.text
    finally:
        await _cleanup_jobs(db_session, [queue_subject])


# --------------------------------------------------------------------------- #
#  Admin CDP destination disable (#2172 gap)                                  #
# --------------------------------------------------------------------------- #

CDP_DISABLE_ACTION = "admin.posthog.cdp.destination.disable"
CDP_DISABLE_REASON = "Disable destination for incident 2172"


async def _disable_audits(
    db_session: AsyncSession, *, actor_id: str
) -> list[models.AdminAuditLog]:
    rows = (
        await db_session.execute(
            select(models.AdminAuditLog)
            .where(
                models.AdminAuditLog.action == CDP_DISABLE_ACTION,
                models.AdminAuditLog.actor_user_id == actor_id,
            )
            .order_by(models.AdminAuditLog.created_at.asc())
        )
    ).scalars().all()
    return list(rows)


@pytest.mark.asyncio
async def test_admin_cdp_disable_requires_admin_and_strict_confirmed_body(
    client: AsyncClient,
    db_session: AsyncSession,
    cdp_configured,
):
    admin_id, _admin_email, admin_headers = await _create_user(db_session, role="admin")
    _uid, _email, user_headers = await _create_user(db_session)
    url = f"/admin/posthog/cdp/destinations/{VALID_DEST}/disable"

    anonymous = await client.post(url, json={"reason": CDP_DISABLE_REASON, "confirm": True})
    assert anonymous.status_code == 401
    forbidden = await client.post(
        url,
        json={"reason": CDP_DISABLE_REASON, "confirm": True},
        headers=user_headers,
    )
    assert forbidden.status_code == 403
    assert _FakeHttp.calls == []

    for bad_body in (
        {"reason": CDP_DISABLE_REASON, "confirm": False},
        {"reason": "no", "confirm": True},
        {"reason": "x" * 1001, "confirm": True},
        {"reason": CDP_DISABLE_REASON, "confirm": True, "inputs": {"url": "https://evil.example"}},
        {"reason": CDP_DISABLE_REASON, "confirm": True, "enabled": True},
    ):
        bad = await client.post(url, json=bad_body, headers=admin_headers)
        assert bad.status_code == 422
        assert "evil.example" not in bad.text
    assert _FakeHttp.calls == []
    assert await _disable_audits(db_session, actor_id=admin_id) == []


@pytest.mark.asyncio
async def test_admin_cdp_disable_fails_closed_when_admin_config_missing(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch,
):
    monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", "")
    monkeypatch.setattr(settings, "POSTHOG_PROJECT_ID", "756020")
    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "https://us.posthog.com")
    monkeypatch.setattr(settings, "POSTHOG_CDP_APPROVED_DESTINATION_IDS", VALID_DEST)
    admin_id, _admin_email, admin_headers = await _create_user(db_session, role="admin")
    _FakeHttp.responses = [_FakeResponse(200, {"id": VALID_DEST})]

    response = await client.post(
        f"/admin/posthog/cdp/destinations/{VALID_DEST}/disable",
        json={"reason": CDP_DISABLE_REASON, "confirm": True},
        headers=admin_headers,
    )
    assert response.status_code == 503
    assert response.headers.get("cache-control") == "no-store"
    detail = response.json()["detail"]
    assert detail["code"] == "not_configured"
    assert detail["status"] == "not_configured"
    assert _FakeHttp.calls == []
    assert "raw" not in response.text.lower()

    audits = await _disable_audits(db_session, actor_id=admin_id)
    assert len(audits) == 1
    row = audits[0]
    assert row.target_type == "posthog_cdp_destination"
    assert row.target_id == VALID_DEST
    assert row.reason == CDP_DISABLE_REASON
    assert row.event_metadata["outcome"] == "failed"
    assert row.event_metadata["code"] == "not_configured"
    assert SECRET_ADMIN not in json.dumps(row.event_metadata)
    assert SECRET_PRIVACY not in json.dumps(row.event_metadata)


@pytest.mark.asyncio
async def test_admin_cdp_disable_rejects_malformed_and_unapproved_before_upstream(
    client: AsyncClient,
    db_session: AsyncSession,
    cdp_configured,
):
    admin_id, _admin_email, admin_headers = await _create_user(db_session, role="admin")
    _FakeHttp.responses = [_FakeResponse(200, {"id": VALID_DEST})]

    for destination_id, expected_code in (
        ("not-a-uuid", "invalid_destination"),
        ("ABCDEFAB-CDEF-4ABC-8DEF-ABCDEFABCDEF", "invalid_destination"),
        (f"{{{VALID_DEST}}}", "invalid_destination"),
        ("../hog_functions/other", "invalid_destination"),
        (OTHER_DEST, "destination_not_approved"),
    ):
        response = await client.post(
            f"/admin/posthog/cdp/destinations/{destination_id}/disable",
            json={"reason": CDP_DISABLE_REASON, "confirm": True},
            headers=admin_headers,
        )
        assert response.status_code in {404, 422} if destination_id.startswith("../") else response.status_code == 422
        if response.status_code == 422:
            assert response.json()["detail"]["code"] == expected_code
        assert _FakeHttp.calls == []

    cdp_configured.setattr(
        settings,
        "POSTHOG_CDP_APPROVED_DESTINATION_IDS",
        f"{VALID_DEST},not-a-uuid",
    )
    invalid_allowlist = await client.post(
        f"/admin/posthog/cdp/destinations/{VALID_DEST}/disable",
        json={"reason": CDP_DISABLE_REASON, "confirm": True},
        headers=admin_headers,
    )
    assert invalid_allowlist.status_code == 503
    assert invalid_allowlist.json()["detail"]["code"] == "not_configured"
    assert _FakeHttp.calls == []

    audits = await _disable_audits(db_session, actor_id=admin_id)
    assert audits
    assert all(row.event_metadata["outcome"] == "failed" for row in audits)
    assert all(row.target_id != "../hog_functions/other" for row in audits)


@pytest.mark.asyncio
async def test_admin_cdp_disable_rejects_upstream_id_type_and_enabled_mismatches(
    client: AsyncClient,
    db_session: AsyncSession,
    cdp_configured,
):
    admin_id, _admin_email, admin_headers = await _create_user(db_session, role="admin")
    url = f"/admin/posthog/cdp/destinations/{VALID_DEST}/disable"
    body = {"reason": CDP_DISABLE_REASON, "confirm": True}

    for payload in (
        {"id": OTHER_DEST, "type": "destination", "enabled": True},
        {"id": VALID_DEST, "type": "transformation", "enabled": True},
        {"id": VALID_DEST, "type": "destination", "enabled": "true"},
        {"id": VALID_DEST, "type": "destination"},
        {"type": "destination", "enabled": True},
    ):
        _FakeHttp.calls = []
        _FakeHttp.responses = [_FakeResponse(200, payload)]
        response = await client.post(url, json=body, headers=admin_headers)
        assert response.status_code == 502
        assert response.json()["detail"]["code"] == "destination_mismatch"
        assert len(_FakeHttp.calls) == 1
        assert _FakeHttp.calls[0]["method"] == "GET"

    _FakeHttp.calls = []
    _FakeHttp.responses = [
        _FakeResponse(200, {"id": VALID_DEST, "type": "destination", "enabled": True}),
        _FakeResponse(
            200,
            {
                "id": VALID_DEST,
                "type": "destination",
                "enabled": True,
                "inputs": {"url": "https://hooks.example/secret", "token": "hidden-token"},
            },
        ),
    ]
    patch_mismatch = await client.post(url, json=body, headers=admin_headers)
    assert patch_mismatch.status_code == 502
    assert patch_mismatch.json()["detail"]["code"] == "destination_mismatch"
    assert [call["method"] for call in _FakeHttp.calls] == ["GET", "PATCH"]
    assert _FakeHttp.calls[1]["json"] == {"enabled": False}
    assert "hooks.example" not in patch_mismatch.text
    assert "hidden-token" not in patch_mismatch.text

    audits = await _disable_audits(db_session, actor_id=admin_id)
    assert len(audits) == 6
    assert all(row.event_metadata["outcome"] == "failed" for row in audits)
    assert all(row.event_metadata["code"] == "destination_mismatch" for row in audits)
    assert all(row.target_id == VALID_DEST for row in audits)


@pytest.mark.asyncio
async def test_admin_cdp_disable_already_disabled_is_idempotent_without_patch(
    client: AsyncClient,
    db_session: AsyncSession,
    cdp_configured,
):
    admin_id, _admin_email, admin_headers = await _create_user(db_session, role="admin")
    url = f"/admin/posthog/cdp/destinations/{VALID_DEST}/disable"
    payload = {
        "id": VALID_DEST,
        "type": "destination",
        "enabled": False,
        "updated_at": "2026-12-02T00:00:00Z",
        "inputs": {"url": "https://hooks.example/secret", "token": "shh"},
        "filters": {"events": ["*"]},
    }
    for _ in range(2):
        _FakeHttp.calls = []
        _FakeHttp.responses = [_FakeResponse(200, payload)]
        response = await client.post(
            url,
            json={"reason": CDP_DISABLE_REASON, "confirm": True},
            headers=admin_headers,
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "id": VALID_DEST,
            "enabled": False,
            "changed": False,
            "updated_at": "2026-12-02T00:00:00Z",
        }
        assert len(_FakeHttp.calls) == 1
        assert _FakeHttp.calls[0]["method"] == "GET"
        assert _FakeHttp.calls[0]["headers"]["Authorization"] == f"Bearer {SECRET_ADMIN}"
        for forbidden_text in (
            "hooks.example",
            "inputs",
            "filters",
            "shh",
            SECRET_ADMIN,
            SECRET_PRIVACY,
        ):
            assert forbidden_text not in response.text

    audits = await _disable_audits(db_session, actor_id=admin_id)
    assert len(audits) == 2
    for row in audits:
        assert row.target_type == "posthog_cdp_destination"
        assert row.target_id == VALID_DEST
        assert row.reason == CDP_DISABLE_REASON
        assert row.event_metadata["outcome"] == "ok"
        assert row.event_metadata["code"] == "already_disabled"
        assert row.event_metadata["changed"] is False
        assert row.event_metadata["before_enabled"] is False
        assert row.event_metadata["after_enabled"] is False


@pytest.mark.asyncio
async def test_admin_cdp_disable_patches_enabled_false_with_admin_key_and_audits(
    client: AsyncClient,
    db_session: AsyncSession,
    cdp_configured,
):
    admin_id, admin_email, admin_headers = await _create_user(db_session, role="admin")
    url = f"/admin/posthog/cdp/destinations/{VALID_DEST}/disable"
    _FakeHttp.responses = [
        _FakeResponse(
            200,
            {
                "id": VALID_DEST,
                "type": "destination",
                "enabled": True,
                "updated_at": "2026-12-02T00:00:00Z",
                "inputs": {"url": "https://hooks.example/secret", "token": "shh"},
                "filters": {"events": ["*"]},
            },
        ),
        _FakeResponse(
            200,
            {
                "id": VALID_DEST,
                "type": "destination",
                "enabled": False,
                "updated_at": "2026-12-31T00:00:00Z",
                "inputs": {"url": "https://hooks.example/other", "token": "shh"},
                "filters": {"events": ["*"]},
            },
        ),
    ]
    response = await client.post(
        url,
        json={"reason": CDP_DISABLE_REASON, "confirm": True},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    assert response.headers.get("cache-control") == "no-store"
    assert response.json() == {
        "id": VALID_DEST,
        "enabled": False,
        "changed": True,
        "updated_at": "2026-12-31T00:00:00Z",
    }
    assert len(_FakeHttp.calls) == 2
    get_call, patch_call = _FakeHttp.calls
    expected_url = (
        f"https://us.posthog.com/api/projects/756020/hog_functions/{VALID_DEST}/"
    )
    assert get_call["method"] == "GET"
    assert get_call["url"] == expected_url
    assert get_call["headers"]["Authorization"] == f"Bearer {SECRET_ADMIN}"
    assert patch_call["method"] == "PATCH"
    assert patch_call["url"] == expected_url
    assert patch_call["json"] == {"enabled": False}
    assert patch_call["headers"]["Authorization"] == f"Bearer {SECRET_ADMIN}"
    assert SECRET_PRIVACY not in json.dumps(patch_call["headers"])

    serialized = response.text
    for forbidden_text in (
        SECRET_ADMIN,
        SECRET_PRIVACY,
        "hooks.example",
        "inputs",
        "filters",
        "shh",
        "supersecretinput",
        admin_email,
    ):
        assert forbidden_text not in serialized

    audits = await _disable_audits(db_session, actor_id=admin_id)
    assert len(audits) == 1
    audit = audits[0]
    assert audit.target_type == "posthog_cdp_destination"
    assert audit.target_id == VALID_DEST
    assert audit.reason == CDP_DISABLE_REASON
    assert audit.before_state == {"enabled": True}
    assert audit.after_state == {"enabled": False}
    assert audit.event_metadata["outcome"] == "ok"
    assert audit.event_metadata["code"] == "disabled"
    assert audit.event_metadata["changed"] is True
    assert audit.event_metadata["before_enabled"] is True
    assert audit.event_metadata["after_enabled"] is False
    serialized_audit = json.dumps(
        {
            "before": audit.before_state,
            "after": audit.after_state,
            "metadata": audit.event_metadata,
            "reason": audit.reason,
            "target_id": audit.target_id,
        }
    )
    for forbidden_text in (SECRET_ADMIN, SECRET_PRIVACY, "hooks.example", "shh"):
        assert forbidden_text not in serialized_audit


@pytest.mark.asyncio
async def test_admin_cdp_disable_maps_upstream_failure_to_safe_code_without_body_leak(
    client: AsyncClient,
    db_session: AsyncSession,
    cdp_configured,
):
    admin_id, _admin_email, admin_headers = await _create_user(db_session, role="admin")
    url = f"/admin/posthog/cdp/destinations/{VALID_DEST}/disable"
    body = {"reason": CDP_DISABLE_REASON, "confirm": True}

    _FakeHttp.responses = [
        _FakeResponse(
            500,
            body='{"detail":"raw secret body https://hooks.example/secret token shh"}',
        )
    ]
    response = await client.post(url, json=body, headers=admin_headers)
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "upstream_error"
    for forbidden_text in (
        "raw secret body",
        "hooks.example",
        "shh",
        SECRET_ADMIN,
        SECRET_PRIVACY,
    ):
        assert forbidden_text not in response.text

    _FakeHttp.calls = []
    _FakeHttp.responses = [_FakeResponse(404, body='{"detail":"gone secret body"}')]
    not_found = await client.post(url, json=body, headers=admin_headers)
    assert not_found.status_code == 404
    assert not_found.json()["detail"]["code"] == "not_found"
    assert "gone secret body" not in not_found.text

    _FakeHttp.calls = []
    _FakeHttp.responses = [
        _FakeResponse(200, {"id": VALID_DEST, "type": "destination", "enabled": True}),
        _FakeResponse(500, body='{"detail":"secret patch body"}'),
    ]
    patch_failure = await client.post(url, json=body, headers=admin_headers)
    assert patch_failure.status_code == 502
    assert patch_failure.json()["detail"]["code"] == "upstream_error"
    assert "secret patch body" not in patch_failure.text
    assert [call["method"] for call in _FakeHttp.calls] == ["GET", "PATCH"]

    audits = await _disable_audits(db_session, actor_id=admin_id)
    assert len(audits) == 3
    by_code = [row.event_metadata["code"] for row in audits]
    assert by_code == ["upstream_error", "not_found", "upstream_error"]
    for row in audits:
        assert row.target_id == VALID_DEST
        assert row.reason == CDP_DISABLE_REASON
        assert row.event_metadata["outcome"] == "failed"
        assert "secret" not in json.dumps(row.event_metadata).lower()
        assert SECRET_ADMIN not in json.dumps(row.event_metadata)
        assert SECRET_PRIVACY not in json.dumps(row.event_metadata)


@pytest.mark.asyncio
async def test_admin_cdp_disable_audit_failure_returns_503(
    client: AsyncClient,
    db_session: AsyncSession,
    cdp_configured,
    monkeypatch,
):
    _admin_id, _admin_email, admin_headers = await _create_user(db_session, role="admin")
    _FakeHttp.responses = [
        _FakeResponse(200, {"id": VALID_DEST, "type": "destination", "enabled": True}),
        _FakeResponse(
            200,
            {"id": VALID_DEST, "type": "destination", "enabled": False},
        ),
    ]

    async def fail_audit(*args, **kwargs):
        raise RuntimeError("audit database unavailable")

    monkeypatch.setattr(admin_posthog_routes, "record_admin_audit", fail_audit)
    response = await client.post(
        f"/admin/posthog/cdp/destinations/{VALID_DEST}/disable",
        json={"reason": CDP_DISABLE_REASON, "confirm": True},
        headers=admin_headers,
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "audit_failed"
    assert "audit database unavailable" not in response.text
    assert [call["method"] for call in _FakeHttp.calls] == ["GET", "PATCH"]
    assert SECRET_ADMIN not in response.text
    assert SECRET_PRIVACY not in response.text
