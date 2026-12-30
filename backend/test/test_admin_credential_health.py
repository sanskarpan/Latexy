"""Read-only admin credential health metadata, redaction, authz and alerts."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.services import admin_alert_service, credential_health_service
from app.services.redis_capacity_service import RedisCapacitySnapshot, redis_capacity_service

SECRET_SENTINELS = [
    "SENTINEL_DODO_TEST_API_KEY_2140",
    "SENTINEL_DODO_TEST_WEBHOOK_KEY_2140",
    "SENTINEL_DODO_LIVE_API_KEY_2140",
    "SENTINEL_DODO_LIVE_WEBHOOK_KEY_2140",
    "SENTINEL_RESEND_API_KEY_2140",
    "SENTINEL_RESEND_WEBHOOK_SECRET_2140",
    "SENTINEL_OPENAI_API_KEY_2140",
    "SENTINEL_ANTHROPIC_API_KEY_2140",
    "SENTINEL_OPENROUTER_API_KEY_2140",
    "SENTINEL_GEMINI_API_KEY_2140",
    "SENTINEL_GITHUB_CLIENT_ID_2140",
    "SENTINEL_GITHUB_CLIENT_SECRET_2140",
    "SENTINEL_DROPBOX_APP_KEY_2140",
    "SENTINEL_DROPBOX_APP_SECRET_2140",
    "SENTINEL_GOOGLE_DRIVE_CLIENT_ID_2140",
    "SENTINEL_GOOGLE_DRIVE_CLIENT_SECRET_2140",
    "SENTINEL_ZOTERO_CLIENT_KEY_2140",
    "SENTINEL_ZOTERO_CLIENT_SECRET_2140",
    "SENTINEL_MENDELEY_CLIENT_ID_2140",
    "SENTINEL_MENDELEY_CLIENT_SECRET_2140",
    "SENTINEL_ENCRYPTION_KEY_2140",
    "SENTINEL_DB_URL_2140",
    "SENTINEL_REDIS_URL_2140",
    "SENTINEL_REDIS_CACHE_URL_2140",
    "SENTINEL_REDIS_PASSWORD_2140",
    "SENTINEL_MINIO_ACCESS_KEY_2140",
    "SENTINEL_MINIO_SECRET_KEY_2140",
    "SENTINEL_SMTP_PASSWORD_2140",
    "SENTINEL_MARKETING_RESEND_KEY_2140",
    "SENTINEL_BYOK_CIPHERTEXT_2140",
    "SENTINEL_BYOK_KEY_NAME_2140",
    "SENTINEL_RAW_PROVIDER_ERROR_2140",
]

FORBIDDEN_RESPONSE_KEYS = {
    "secret",
    "secrets",
    "value",
    "values",
    "prefix",
    "key_prefix",
    "ciphertext",
    "encrypted_key",
    "key_name",
    "fingerprint",
    "fingerprints",
    "token",
    "tokens",
    "password",
    "url",
    "database_url",
    "redis_url",
    "last_error",
    "raw_error",
    "error",
    "payload",
    "payload_sha256",
    "user_id",
    "user_ids",
    "recipient_hash",
    "client_secret",
    "api_key",
}


@pytest.fixture(autouse=True)
async def _clean_credential_health_rows(db_session: AsyncSession):
    async def clean() -> None:
        await db_session.execute(
            text("DELETE FROM admin_alerts WHERE dedupe_key LIKE 'credentials.%'")
        )
        await db_session.execute(text("DELETE FROM billing_webhook_events"))
        await db_session.execute(text("DELETE FROM email_delivery_events"))
        await db_session.execute(text("DELETE FROM llm_call_attempts"))
        await db_session.execute(text("DELETE FROM user_api_keys"))
        await db_session.execute(
            text("DELETE FROM session WHERE token LIKE 'test_sess_cred_health_%'")
        )
        await db_session.execute(
            text("DELETE FROM users WHERE email LIKE 'test_cred_health_%@example.com'")
        )
        await db_session.commit()

    await clean()
    yield
    await clean()


@pytest.fixture(autouse=True)
def _baseline_credential_settings(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "BILLING_MODE", "auto")
    monkeypatch.setattr(settings, "DODO_MODE", "test")
    for field in (
        "DODO_TEST_API_KEY",
        "DODO_TEST_WEBHOOK_KEY",
        "DODO_LIVE_API_KEY",
        "DODO_LIVE_WEBHOOK_KEY",
        "RESEND_API_KEY",
        "RESEND_WEBHOOK_SECRET",
        "RESEND_MARKETING_API_KEY",
        "SMTP_PASSWORD",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_DRIVE_CLIENT_ID",
        "GOOGLE_DRIVE_CLIENT_SECRET",
        "GITHUB_CLIENT_ID",
        "GITHUB_CLIENT_SECRET",
        "DROPBOX_APP_KEY",
        "DROPBOX_APP_SECRET",
        "ZOTERO_CLIENT_KEY",
        "ZOTERO_CLIENT_SECRET",
        "MENDELEY_CLIENT_ID",
        "MENDELEY_CLIENT_SECRET",
        "REDIS_PASSWORD",
    ):
        monkeypatch.setattr(settings, field, "")
    monkeypatch.setattr(settings, "EMAIL_ENABLED", False)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    monkeypatch.setattr(settings, "CREDENTIAL_ROTATED_AT", "{}")
    monkeypatch.setattr(settings, "CREDENTIAL_EXPIRES_AT", "{}")
    monkeypatch.setattr(settings, "CREDENTIAL_ROTATION_MAX_AGE_DAYS", 90)


async def _create_user(
    db: AsyncSession, *, role: str = "user"
) -> tuple[str, str]:
    user_id = str(uuid.uuid4())
    email = f"test_cred_health_{uuid.uuid4().hex}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, 'Credential Health User', :role, true, 'free', 'active', false)"
        ),
        {"id": user_id, "email": email, "role": role},
    )
    await db.commit()
    return user_id, email


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_cred_health_{uuid.uuid4().hex}"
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


async def _headers(db: AsyncSession, role: str = "admin") -> dict[str, str]:
    user_id, _ = await _create_user(db, role=role)
    return await _session_headers(db, user_id)


async def _get_health(
    client: AsyncClient, db: AsyncSession
) -> tuple[Any, dict[str, Any]]:
    admin_headers = await _headers(db, "admin")
    response = await client.get("/admin/credentials/health", headers=admin_headers)
    assert response.status_code == 200, response.text
    return response, response.json()


def _provider(body: dict[str, Any], provider: str) -> dict[str, Any]:
    return next(row for row in body["providers"] if row["provider"] == provider)


def _collect_keys(value: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(str(key))
            keys.update(_collect_keys(item))
    elif isinstance(value, list):
        for item in value:
            keys.update(_collect_keys(item))
    return keys


def _assert_no_sentinels(payload: str, *, allowed: list[str] | None = None) -> None:
    for sentinel in SECRET_SENTINELS:
        if allowed is not None and sentinel in allowed:
            continue
        assert sentinel not in payload


async def _insert_billing_event(
    db: AsyncSession,
    *,
    status: str,
    received_at: datetime,
    processed_at: datetime | None = None,
    acknowledged_at: datetime | None = None,
    last_error: str | None = None,
) -> None:
    await db.execute(
        text(
            "INSERT INTO billing_webhook_events "
            "(id, provider, event_id, event_type, payload_sha256, status, attempts, "
            "received_at, processed_at, acknowledged_at, last_error) "
            "VALUES (:id, 'dodo', :event_id, 'payment.succeeded', :sha, :status, 1, "
            ":received_at, :processed_at, :acknowledged_at, :last_error)"
        ),
        {
            "id": str(uuid.uuid4()),
            "event_id": f"test_cred_health_evt_{uuid.uuid4().hex}",
            "sha": "a" * 64,
            "status": status,
            "received_at": received_at,
            "processed_at": processed_at,
            "acknowledged_at": acknowledged_at,
            "last_error": last_error,
        },
    )
    await db.commit()


async def _insert_email_event(
    db: AsyncSession,
    *,
    event_type: str,
    occurred_at: datetime,
    event_id: str | None = None,
) -> None:
    await db.execute(
        text(
            "INSERT INTO email_delivery_events "
            "(id, provider, provider_event_id, event_type, occurred_at, received_at) "
            "VALUES (:id, 'resend', :event_id, :event_type, :occurred_at, :received_at)"
        ),
        {
            "id": str(uuid.uuid4()),
            "event_id": event_id or f"test_cred_health_email_{uuid.uuid4().hex}",
            "event_type": event_type,
            "occurred_at": occurred_at,
            "received_at": occurred_at,
        },
    )
    await db.commit()


async def _insert_llm_attempt(
    db: AsyncSession,
    *,
    provider: str,
    status: str,
    occurred_at: datetime,
    error_class: str | None = None,
    feature: str = "test_cred_health_feature",
    plan: str = "free",
) -> None:
    await db.execute(
        text(
            "INSERT INTO llm_call_attempts "
            "(occurred_at, provider, model, feature, plan, attempt_number, status, "
            "retry_reason, error_class) "
            "VALUES (:occurred_at, :provider, 'test_cred_health_model', :feature, "
            ":plan, 1, :status, 'none', :error_class)"
        ),
        {
            "occurred_at": occurred_at,
            "provider": provider,
            "feature": feature,
            "plan": plan,
            "status": status,
            "error_class": error_class,
        },
    )
    await db.commit()


async def _insert_user_key(
    db: AsyncSession,
    *,
    user_id: str,
    provider: str,
    active: bool = True,
    last_validated: datetime | None = None,
    created_at: datetime | None = None,
    encrypted_key: str = "test_cred_health_ciphertext",
    key_name: str = "test_cred_health_key_name",
) -> None:
    await db.execute(
        text(
            "INSERT INTO user_api_keys "
            "(id, user_id, provider, encrypted_key, key_name, is_active, "
            "last_validated, created_at) "
            "VALUES (:id, :uid, :provider, :encrypted, :name, :active, "
            ":last_validated, :created_at)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "provider": provider,
            "encrypted": encrypted_key,
            "name": key_name,
            "active": active,
            "last_validated": last_validated,
            "created_at": created_at or datetime.now(timezone.utc),
        },
    )
    await db.commit()


async def test_credential_health_is_admin_only(
    client: AsyncClient, db_session: AsyncSession
):
    unauthenticated = await client.get("/admin/credentials/health")
    assert unauthenticated.status_code == 401

    for role in ("user", "support"):
        headers = await _headers(db_session, role)
        forbidden = await client.get("/admin/credentials/health", headers=headers)
        assert forbidden.status_code == 403, role

    response, body = await _get_health(client, db_session)
    assert body["aggregate_only"] is True
    assert body["minimum_cohort_size"] == 5
    assert body["rotation_max_age_days"] == 90
    assert body["invalid_rotation_metadata"] is False
    assert body["invalid_expiry_metadata"] is False
    providers = {row["provider"] for row in body["providers"]}
    assert {
        "dodo",
        "resend",
        "openai",
        "anthropic",
        "openrouter",
        "gemini",
        "github",
        "dropbox",
        "google_drive",
        "zotero",
        "mendeley",
        "database",
        "redis",
        "storage",
        "api_key_encryption",
    } <= providers
    for row in body["providers"]:
        assert row["mode"] in {"test", "live", "not_applicable"}
        assert row["status"] in credential_health_service.ALLOWED_STATUSES
        assert row["rotation"]["rotation_status"] in {
            "ok",
            "rotation_due",
            "expired",
            "unknown",
        }
        assert row["usage_evidence"]["window_days"] == 30
        assert row["webhook_verification"]["status"] in {
            "configured",
            "unconfigured",
            "verified",
            "not_applicable",
        }
    _assert_no_sentinels(response.text)


async def test_dodo_missing_partial_and_mode_configuration(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    _, body = await _get_health(client, db_session)
    dodo = _provider(body, "dodo")
    assert dodo["configured"] is False
    assert dodo["mode"] == "test"
    assert dodo["status"] == "missing"
    assert dodo["missing_components"] == ["api_key", "webhook_key"]
    assert dodo["rotation"]["key_age_days"] is None
    assert dodo["rotation"]["rotation_status"] == "unknown"
    assert dodo["rotation"]["rotation_source"] == "unknown"
    assert dodo["webhook_verification"]["status"] == "unconfigured"

    monkeypatch.setattr(settings, "DODO_MODE", "test")
    monkeypatch.setattr(settings, "DODO_TEST_API_KEY", "SENTINEL_DODO_TEST_API_KEY_2140")
    monkeypatch.setattr(
        settings, "DODO_TEST_WEBHOOK_KEY", "SENTINEL_DODO_TEST_WEBHOOK_KEY_2140"
    )
    response, body = await _get_health(client, db_session)
    dodo = _provider(body, "dodo")
    assert dodo["configured"] is True
    assert dodo["mode"] == "test"
    assert dodo["status"] == "configured_unverified"
    assert dodo["missing_components"] == []
    assert dodo["webhook_verification"]["status"] == "configured"
    _assert_no_sentinels(response.text)

    monkeypatch.setattr(settings, "DODO_MODE", "live")
    monkeypatch.setattr(settings, "DODO_LIVE_API_KEY", "SENTINEL_DODO_LIVE_API_KEY_2140")
    monkeypatch.setattr(
        settings, "DODO_LIVE_WEBHOOK_KEY", "SENTINEL_DODO_LIVE_WEBHOOK_KEY_2140"
    )
    response, body = await _get_health(client, db_session)
    dodo = _provider(body, "dodo")
    assert dodo["configured"] is True
    assert dodo["mode"] == "live"
    assert dodo["status"] == "configured_unverified"
    assert dodo["webhook_verification"]["status"] == "configured"
    _assert_no_sentinels(response.text)

    monkeypatch.setattr(settings, "DODO_MODE", "test")
    monkeypatch.setattr(settings, "DODO_TEST_WEBHOOK_KEY", "")
    response, body = await _get_health(client, db_session)
    dodo = _provider(body, "dodo")
    assert dodo["configured"] is False
    assert dodo["status"] == "incomplete"
    assert dodo["missing_components"] == ["webhook_key"]
    _assert_no_sentinels(response.text)


async def test_dodo_webhook_evidence_is_operational_not_credential_validation(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(settings, "DODO_MODE", "live")
    monkeypatch.setattr(settings, "DODO_LIVE_API_KEY", "SENTINEL_DODO_LIVE_API_KEY_2140")
    monkeypatch.setattr(
        settings, "DODO_LIVE_WEBHOOK_KEY", "SENTINEL_DODO_LIVE_WEBHOOK_KEY_2140"
    )
    await _insert_billing_event(
        db_session,
        status="processed",
        received_at=now - timedelta(days=2),
        processed_at=now - timedelta(days=2),
    )
    _, body = await _get_health(client, db_session)
    dodo = _provider(body, "dodo")
    # BillingWebhookEvent has no mode column, so the event cannot verify the
    # active live-mode credential.
    assert dodo["status"] == "configured_unverified"
    assert dodo["last_validation_source"] == "none"
    assert dodo["last_successful_validation"] is None
    assert dodo["last_validation_failure"] is None
    assert dodo["recent_failure_count"] == 0
    assert dodo["failure_classes"] == []
    assert dodo["webhook_verification"]["status"] == "configured"
    assert dodo["webhook_verification"]["last_verified_at"] is None
    assert dodo["usage_evidence"]["available"] is True
    assert dodo["usage_evidence"]["success_count"] == 1
    assert dodo["usage_evidence"]["error_count"] == 0
    assert "does not record the active Dodo mode" in dodo["usage_evidence"]["note"]

    await _insert_billing_event(
        db_session,
        status="failed",
        received_at=now - timedelta(minutes=30),
        last_error="SENTINEL_RAW_PROVIDER_ERROR_2140",
    )
    response, body = await _get_health(client, db_session)
    dodo = _provider(body, "dodo")
    # Handler failures never prove the signing key is wrong.
    assert dodo["status"] == "configured_unverified"
    assert dodo["webhook_verification"]["status"] == "configured"
    assert dodo["last_validation_failure"] is None
    assert dodo["recent_failure_count"] == 0
    assert dodo["failure_classes"] == []
    assert dodo["usage_evidence"]["error_count"] == 1
    assert dodo["usage_evidence"]["error_classes"] == [
        {"class": "webhook_handler_failure", "count": 1}
    ]
    _assert_no_sentinels(response.text)
    assert "SENTINEL_RAW_PROVIDER_ERROR_2140" not in response.text

    signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    assert not any(signal["dedupe_key"] == "credentials.invalid" for signal in signals)

    monkeypatch.setattr(
        settings,
        "CREDENTIAL_ROTATED_AT",
        json.dumps({"dodo": (now - timedelta(days=120)).isoformat()}),
    )
    _, body = await _get_health(client, db_session)
    dodo = _provider(body, "dodo")
    assert dodo["status"] == "rotation_due"
    assert dodo["rotation"]["rotation_due"] is True
    assert dodo["rotation"]["rotation_status"] == "rotation_due"
    assert dodo["rotation"]["rotation_source"] == "operator_metadata"
    assert dodo["rotation"]["key_age_days"] is not None
    assert dodo["rotation"]["key_age_days"] >= 119
    assert dodo["rotation"]["rotation_due_at"] is not None

    monkeypatch.setattr(
        settings,
        "CREDENTIAL_EXPIRES_AT",
        json.dumps({"dodo": (now - timedelta(days=1)).isoformat()}),
    )
    _, body = await _get_health(client, db_session)
    dodo = _provider(body, "dodo")
    assert dodo["status"] == "expired"
    assert dodo["rotation"]["expired"] is True
    assert dodo["rotation"]["rotation_status"] == "expired"


async def test_email_resend_per_message_events_are_not_credential_failures(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    now = datetime.now(timezone.utc)
    _, body = await _get_health(client, db_session)
    resend = _provider(body, "resend")
    assert resend["configured"] is False
    assert resend["mode"] == "not_applicable"
    assert resend["status"] == "missing"
    assert resend["missing_components"] == [
        "resend_api_key",
        "resend_webhook_secret",
    ]
    assert resend["webhook_verification"]["status"] == "unconfigured"

    monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "SENTINEL_RESEND_API_KEY_2140")
    monkeypatch.setattr(
        settings, "RESEND_WEBHOOK_SECRET", "SENTINEL_RESEND_WEBHOOK_SECRET_2140"
    )
    _, body = await _get_health(client, db_session)
    resend = _provider(body, "resend")
    assert resend["configured"] is True
    assert resend["mode"] == "live"
    assert resend["status"] == "configured_unverified"
    assert resend["webhook_verification"]["status"] == "configured"

    await _insert_email_event(
        db_session,
        event_type="email.delivered",
        occurred_at=now - timedelta(hours=2),
    )
    await _insert_email_event(
        db_session,
        event_type="email.bounced",
        occurred_at=now - timedelta(hours=1),
    )
    response, body = await _get_health(client, db_session)
    resend = _provider(body, "resend")
    assert resend["status"] == "configured_unverified"
    assert resend["last_validation_source"] == "none"
    assert resend["last_successful_validation"] is None
    assert resend["last_validation_failure"] is None
    assert resend["recent_failure_count"] == 0
    assert resend["failure_classes"] == []
    assert resend["webhook_verification"]["status"] == "verified"
    assert resend["webhook_verification"]["last_verified_at"] is not None
    assert resend["usage_evidence"]["success_count"] == 1
    assert resend["usage_evidence"]["error_count"] == 1
    assert resend["usage_evidence"]["error_classes"] == [
        {"class": "email.bounced", "count": 1}
    ]
    _assert_no_sentinels(response.text)

    await _insert_email_event(
        db_session,
        event_type="email.failed",
        occurred_at=now,
    )
    _, body = await _get_health(client, db_session)
    resend = _provider(body, "resend")
    assert resend["status"] == "configured_unverified"
    assert resend["usage_evidence"]["error_count"] == 2
    assert {item["class"]: item["count"] for item in resend["usage_evidence"]["error_classes"]} == {
        "email.bounced": 1,
        "email.failed": 1,
    }
    signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    assert not any(signal["dedupe_key"] == "credentials.invalid" for signal in signals)

    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "smtp")
    _, body = await _get_health(client, db_session)
    resend = _provider(body, "resend")
    assert resend["mode"] == "not_applicable"
    assert resend["webhook_verification"]["status"] == "configured"
    assert resend["webhook_verification"]["last_verified_at"] is None


async def test_pre_rotation_evidence_is_ignored(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "SENTINEL_RESEND_API_KEY_2140")
    monkeypatch.setattr(
        settings, "RESEND_WEBHOOK_SECRET", "SENTINEL_RESEND_WEBHOOK_SECRET_2140"
    )
    monkeypatch.setattr(settings, "DODO_MODE", "live")
    monkeypatch.setattr(settings, "DODO_LIVE_API_KEY", "SENTINEL_DODO_LIVE_API_KEY_2140")
    monkeypatch.setattr(
        settings, "DODO_LIVE_WEBHOOK_KEY", "SENTINEL_DODO_LIVE_WEBHOOK_KEY_2140"
    )
    await _insert_email_event(
        db_session,
        event_type="email.delivered",
        occurred_at=now - timedelta(days=2),
    )
    await _insert_billing_event(
        db_session,
        status="processed",
        received_at=now - timedelta(days=2),
        processed_at=now - timedelta(days=2),
    )
    monkeypatch.setattr(
        settings,
        "CREDENTIAL_ROTATED_AT",
        json.dumps(
            {
                "resend": (now - timedelta(days=1)).isoformat(),
                "dodo": (now - timedelta(days=1)).isoformat(),
            }
        ),
    )
    _, body = await _get_health(client, db_session)
    resend = _provider(body, "resend")
    assert resend["status"] == "configured_unverified"
    assert resend["webhook_verification"]["status"] == "configured"
    assert resend["webhook_verification"]["last_verified_at"] is None
    dodo = _provider(body, "dodo")
    assert dodo["status"] == "configured_unverified"
    assert dodo["webhook_verification"]["status"] == "configured"
    assert dodo["webhook_verification"]["last_verified_at"] is None

    # A fresh post-rotation signed event verifies the active webhook secret.
    await _insert_email_event(
        db_session,
        event_type="email.delivered",
        occurred_at=now - timedelta(minutes=10),
    )
    _, body = await _get_health(client, db_session)
    resend = _provider(body, "resend")
    assert resend["webhook_verification"]["status"] == "verified"
    assert resend["webhook_verification"]["last_verified_at"] is not None
    assert resend["status"] == "configured_unverified"


async def test_ai_provider_usage_telemetry_is_informational_only(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "SENTINEL_OPENAI_API_KEY_2140")
    response, body = await _get_health(client, db_session)
    openai = _provider(body, "openai")
    assert openai["configured"] is True
    assert openai["mode"] == "not_applicable"
    assert openai["status"] == "configured_unverified"
    assert openai["last_validation_source"] == "none"
    assert openai["last_successful_validation"] is None
    assert openai["missing_components"] == []
    assert openai["webhook_verification"]["status"] == "not_applicable"
    anthropic = _provider(body, "anthropic")
    assert anthropic["configured"] is False
    assert anthropic["status"] == "missing"
    assert anthropic["missing_components"] == ["api_key"]
    _assert_no_sentinels(response.text)

    await _insert_llm_attempt(
        db_session,
        provider="openai",
        status="success",
        occurred_at=now - timedelta(hours=2),
    )
    await _insert_llm_attempt(
        db_session,
        provider="openai",
        status="error",
        occurred_at=now - timedelta(hours=1),
        error_class="rate_limit",
    )
    await _insert_llm_attempt(
        db_session,
        provider="openai",
        status="timeout",
        occurred_at=now - timedelta(minutes=30),
        error_class="timeout",
    )
    await _insert_llm_attempt(
        db_session,
        provider="openai",
        status="cancelled",
        occurred_at=now - timedelta(minutes=20),
        error_class="cancelled",
    )
    await _insert_llm_attempt(
        db_session,
        provider="openai",
        status="error",
        occurred_at=now - timedelta(minutes=10),
        error_class="provider_error",
        plan="byok",
        feature="test_cred_health_byok",
    )
    await _insert_llm_attempt(
        db_session,
        provider="openai",
        status="error",
        occurred_at=now - timedelta(days=45),
        error_class="rate_limit",
    )
    _, body = await _get_health(client, db_session)
    openai = _provider(body, "openai")
    # LLM telemetry mixes BYOK and platform keys and records request outcomes;
    # even cancelled/timeout/rate-limit/stale failures never fail the credential.
    assert openai["status"] == "configured_unverified"
    assert openai["last_validation_source"] == "none"
    assert openai["last_successful_validation"] is None
    assert openai["last_validation_failure"] is None
    assert openai["recent_failure_count"] == 0
    assert openai["failure_classes"] == []
    usage = openai["usage_evidence"]
    assert usage["available"] is True
    assert usage["window_days"] == 30
    assert usage["success_count"] == 1
    assert usage["error_count"] == 4
    assert {item["class"]: item["count"] for item in usage["error_classes"]} == {
        "cancelled": 1,
        "provider_error": 1,
        "rate_limit": 1,
        "timeout": 1,
    }
    assert "BYOK and platform-key calls cannot be separated" in usage["note"]

    signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    assert not any(signal["dedupe_key"] == "credentials.invalid" for signal in signals)

    monkeypatch.setattr(
        settings,
        "CREDENTIAL_ROTATED_AT",
        json.dumps({"openai": (now - timedelta(days=180)).isoformat()}),
    )
    _, body = await _get_health(client, db_session)
    openai = _provider(body, "openai")
    assert openai["status"] == "rotation_due"
    assert openai["rotation"]["rotation_due"] is True


async def test_oauth_and_infrastructure_metadata_never_exposes_values(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "SENTINEL_GITHUB_CLIENT_ID_2140")
    monkeypatch.setattr(
        settings, "GITHUB_CLIENT_SECRET", "SENTINEL_GITHUB_CLIENT_SECRET_2140"
    )
    monkeypatch.setattr(
        settings, "GITHUB_OAUTH_REDIRECT_URI", "https://latexy.example/github/callback"
    )
    monkeypatch.setattr(settings, "DROPBOX_APP_KEY", "SENTINEL_DROPBOX_APP_KEY_2140")
    monkeypatch.setattr(settings, "DROPBOX_REDIRECT_URI", "")
    monkeypatch.setattr(
        settings, "GOOGLE_DRIVE_CLIENT_ID", "SENTINEL_GOOGLE_DRIVE_CLIENT_ID_2140"
    )
    monkeypatch.setattr(
        settings,
        "GOOGLE_DRIVE_CLIENT_SECRET",
        "SENTINEL_GOOGLE_DRIVE_CLIENT_SECRET_2140",
    )
    monkeypatch.setattr(settings, "GOOGLE_DRIVE_REDIRECT_URI", "")
    monkeypatch.setattr(settings, "ZOTERO_CLIENT_KEY", "SENTINEL_ZOTERO_CLIENT_KEY_2140")
    monkeypatch.setattr(
        settings, "ZOTERO_CLIENT_SECRET", "SENTINEL_ZOTERO_CLIENT_SECRET_2140"
    )
    monkeypatch.setattr(settings, "ZOTERO_REDIRECT_URI", "not-a-url")
    monkeypatch.setattr(settings, "DATABASE_URL", "SENTINEL_DB_URL_2140")
    monkeypatch.setattr(settings, "REDIS_URL", "SENTINEL_REDIS_URL_2140")
    monkeypatch.setattr(settings, "REDIS_CACHE_URL", "SENTINEL_REDIS_CACHE_URL_2140")
    monkeypatch.setattr(settings, "REDIS_PASSWORD", "SENTINEL_REDIS_PASSWORD_2140")
    monkeypatch.setattr(settings, "MINIO_ACCESS_KEY", "SENTINEL_MINIO_ACCESS_KEY_2140")
    monkeypatch.setattr(settings, "MINIO_SECRET_KEY", "SENTINEL_MINIO_SECRET_KEY_2140")
    monkeypatch.setattr(settings, "MINIO_BUCKET", "test_cred_health_bucket")
    monkeypatch.setattr(
        settings, "API_KEY_ENCRYPTION_KEY", "SENTINEL_ENCRYPTION_KEY_2140"
    )

    response, body = await _get_health(client, db_session)
    github = _provider(body, "github")
    assert github["configured"] is True
    assert github["status"] == "configured_unverified"
    dropbox = _provider(body, "dropbox")
    assert dropbox["configured"] is False
    assert dropbox["status"] == "incomplete"
    assert "client_credentials" in dropbox["missing_components"]
    google_drive = _provider(body, "google_drive")
    assert google_drive["configured"] is False
    assert google_drive["status"] == "incomplete"
    assert "valid_callback_uri" in google_drive["missing_components"]
    zotero = _provider(body, "zotero")
    assert zotero["configured"] is False
    assert zotero["status"] == "incomplete"
    assert "valid_callback_uri" in zotero["missing_components"]
    mendeley = _provider(body, "mendeley")
    assert mendeley["configured"] is False
    assert mendeley["status"] == "missing"

    for provider_name in ("database", "redis", "storage", "api_key_encryption"):
        row = _provider(body, provider_name)
        assert row["configured"] is True
        assert row["status"] == "configured_unverified"
        assert row["mode"] == "not_applicable"
        assert row["last_successful_validation"] is None

    _assert_no_sentinels(response.text)
    assert "not-a-url" not in response.text
    assert set(body.keys()).isdisjoint(FORBIDDEN_RESPONSE_KEYS)
    assert _collect_keys(body).isdisjoint(FORBIDDEN_RESPONSE_KEYS)


async def test_rotation_metadata_defaults_malformed_and_fresh(
    client: AsyncClient, db_session: AsyncSession, monkeypatch, caplog
):
    now = datetime.now(timezone.utc)
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(settings, "CREDENTIAL_ROTATED_AT", "{not-json")
    response, body = await _get_health(client, db_session)
    assert body["invalid_rotation_metadata"] is True
    assert body["invalid_expiry_metadata"] is False
    dodo = _provider(body, "dodo")
    assert dodo["rotation"]["key_age_days"] is None
    assert dodo["rotation"]["rotation_status"] == "unknown"
    assert dodo["rotation"]["rotation_source"] == "unknown"
    assert dodo["rotation"]["rotation_due"] is False
    assert dodo["invalid_rotation_metadata"] is True
    assert dodo["invalid_expiry_metadata"] is False
    assert any("CREDENTIAL_ROTATED_AT" in note for note in body["notes"])
    assert "not-json" not in response.text
    assert "not-json" not in caplog.text

    signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    metadata_signal = next(
        signal
        for signal in signals
        if signal["dedupe_key"] == "credentials.metadata_invalid"
    )
    assert metadata_signal["payload"]["invalid_rotation_metadata"] is True
    assert metadata_signal["payload"]["invalid_expiry_metadata"] is False
    assert metadata_signal["payload"]["count"] == len(body["providers"])
    assert "not-json" not in json.dumps(signals)

    monkeypatch.setattr(
        settings,
        "CREDENTIAL_ROTATED_AT",
        json.dumps(
            {
                "dodo": "not-a-date",
                "unexpected_provider": (now - timedelta(days=999)).isoformat(),
            }
        ),
    )
    response, body = await _get_health(client, db_session)
    assert body["invalid_rotation_metadata"] is True
    dodo = _provider(body, "dodo")
    assert dodo["rotation"]["rotation_status"] == "unknown"
    assert dodo["invalid_rotation_metadata"] is True
    assert "unexpected_provider" not in response.text
    assert "not-a-date" not in response.text

    monkeypatch.setattr(settings, "CREDENTIAL_ROTATED_AT", "{}")
    monkeypatch.setattr(settings, "CREDENTIAL_EXPIRES_AT", "{broken")
    response, body = await _get_health(client, db_session)
    assert body["invalid_rotation_metadata"] is False
    assert body["invalid_expiry_metadata"] is True
    dodo = _provider(body, "dodo")
    assert dodo["invalid_expiry_metadata"] is True
    assert "broken" not in response.text
    signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    metadata_signal = next(
        signal
        for signal in signals
        if signal["dedupe_key"] == "credentials.metadata_invalid"
    )
    assert metadata_signal["payload"]["invalid_expiry_metadata"] is True
    assert "broken" not in json.dumps(signals)

    monkeypatch.setattr(settings, "CREDENTIAL_EXPIRES_AT", "{}")
    monkeypatch.setattr(
        settings,
        "CREDENTIAL_ROTATED_AT",
        json.dumps({"dodo": (now - timedelta(days=10)).date().isoformat()}),
    )
    _, body = await _get_health(client, db_session)
    assert body["invalid_rotation_metadata"] is False
    dodo = _provider(body, "dodo")
    assert dodo["rotation"]["rotation_status"] == "ok"
    assert dodo["rotation"]["rotation_source"] == "operator_metadata"
    assert dodo["rotation"]["key_age_days"] is not None
    assert 9 <= dodo["rotation"]["key_age_days"] <= 11
    assert dodo["rotation"]["rotation_due"] is False
    assert dodo["rotation"]["rotation_due_at"] is not None


async def test_incomplete_and_expired_provider_are_both_visible_and_alerted(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "SENTINEL_RESEND_API_KEY_2140")
    monkeypatch.setattr(
        settings,
        "CREDENTIAL_EXPIRES_AT",
        json.dumps({"resend": (now - timedelta(days=1)).isoformat()}),
    )
    _, body = await _get_health(client, db_session)
    resend = _provider(body, "resend")
    assert resend["configured"] is True
    assert resend["status"] == "expired"
    assert "resend_webhook_secret" in resend["missing_components"]
    assert resend["rotation"]["expired"] is True
    assert resend["rotation"]["rotation_status"] == "expired"

    signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    expired = next(
        signal
        for signal in signals
        if signal["dedupe_key"] == "credentials.expired"
    )
    assert expired["severity"] == "critical"
    assert "resend" in expired["payload"]["providers"]
    missing = next(
        signal
        for signal in signals
        if signal["dedupe_key"] == "credentials.missing"
    )
    assert "resend" in missing["payload"]["providers"]


async def test_byok_aggregate_cohort_suppression_and_redaction(
    client: AsyncClient, db_session: AsyncSession
):
    now = datetime.now(timezone.utc)
    users: list[str] = []
    for _ in range(5):
        user_id, _ = await _create_user(db_session)
        users.append(user_id)
    await _insert_user_key(
        db_session,
        user_id=users[0],
        provider="openai",
        last_validated=now - timedelta(days=5),
        created_at=now - timedelta(days=30),
        encrypted_key="SENTINEL_BYOK_CIPHERTEXT_2140",
        key_name="SENTINEL_BYOK_KEY_NAME_2140",
    )
    await _insert_user_key(
        db_session,
        user_id=users[1],
        provider="openai",
        last_validated=now - timedelta(days=120),
        created_at=now - timedelta(days=200),
        encrypted_key="SENTINEL_BYOK_CIPHERTEXT_2140",
        key_name="SENTINEL_BYOK_KEY_NAME_2140",
    )
    await _insert_user_key(
        db_session,
        user_id=users[2],
        provider="openai",
        last_validated=None,
        created_at=now - timedelta(days=10),
        encrypted_key="SENTINEL_BYOK_CIPHERTEXT_2140",
        key_name="SENTINEL_BYOK_KEY_NAME_2140",
    )
    await _insert_user_key(
        db_session,
        user_id=users[3],
        provider="openai",
        last_validated=None,
        created_at=now - timedelta(days=200),
        encrypted_key="SENTINEL_BYOK_CIPHERTEXT_2140",
        key_name="SENTINEL_BYOK_KEY_NAME_2140",
    )
    await _insert_user_key(
        db_session,
        user_id=users[4],
        provider="openai",
        last_validated=now - timedelta(days=1),
        created_at=now - timedelta(days=200),
        encrypted_key="SENTINEL_BYOK_CIPHERTEXT_2140",
        key_name="SENTINEL_BYOK_KEY_NAME_2140",
    )

    hidden_users: list[str] = []
    for _ in range(2):
        user_id, _ = await _create_user(db_session)
        hidden_users.append(user_id)
        await _insert_user_key(
            db_session,
            user_id=user_id,
            provider="anthropic",
            encrypted_key="SENTINEL_BYOK_CIPHERTEXT_2140",
            key_name="SENTINEL_BYOK_KEY_NAME_2140",
        )

    response, body = await _get_health(client, db_session)
    byok = body["byok"]
    assert byok["minimum_cohort_size"] == 5
    assert byok["suppressed_provider_groups"] >= 1
    providers = {row["provider"]: row for row in byok["providers"]}
    assert "anthropic" not in providers
    assert "openai" in providers
    openai = providers["openai"]
    assert openai == {
        "provider": "openai",
        "active_keys": 5,
        "validated_keys": 3,
        "never_validated_keys": 2,
        "rotation_due_keys": 3,
        "stale_keys": 1,
        "users": 5,
    }
    assert "created_at" in byok["note"]
    _assert_no_sentinels(response.text)
    for user_id in [*users, *hidden_users]:
        assert user_id not in response.text
    assert _collect_keys(body).isdisjoint(FORBIDDEN_RESPONSE_KEYS)


async def test_byok_rotation_age_uses_key_set_time_not_validation_age(
    client: AsyncClient, db_session: AsyncSession
):
    now = datetime.now(timezone.utc)
    users: list[str] = []
    for _ in range(5):
        user_id, _ = await _create_user(db_session)
        users.append(user_id)
    # Old keys validated recently: rotation due, validation fresh.
    for user_id in users[:3]:
        await _insert_user_key(
            db_session,
            user_id=user_id,
            provider="anthropic",
            last_validated=now - timedelta(days=1),
            created_at=now - timedelta(days=200),
        )
    # New keys whose last validation is stale: not rotation due, stale validation.
    for user_id in users[3:]:
        await _insert_user_key(
            db_session,
            user_id=user_id,
            provider="anthropic",
            last_validated=now - timedelta(days=200),
            created_at=now - timedelta(days=10),
        )
    _, body = await _get_health(client, db_session)
    providers = {row["provider"]: row for row in body["byok"]["providers"]}
    assert providers["anthropic"] == {
        "provider": "anthropic",
        "active_keys": 5,
        "validated_keys": 5,
        "never_validated_keys": 0,
        "rotation_due_keys": 3,
        "stale_keys": 2,
        "users": 5,
    }


async def test_full_redaction_of_every_secret_setting(
    client: AsyncClient, db_session: AsyncSession, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(settings, "DODO_MODE", "test")
    monkeypatch.setattr(settings, "DODO_TEST_API_KEY", "SENTINEL_DODO_TEST_API_KEY_2140")
    monkeypatch.setattr(
        settings, "DODO_TEST_WEBHOOK_KEY", "SENTINEL_DODO_TEST_WEBHOOK_KEY_2140"
    )
    monkeypatch.setattr(settings, "DODO_LIVE_API_KEY", "SENTINEL_DODO_LIVE_API_KEY_2140")
    monkeypatch.setattr(
        settings, "DODO_LIVE_WEBHOOK_KEY", "SENTINEL_DODO_LIVE_WEBHOOK_KEY_2140"
    )
    monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "SENTINEL_RESEND_API_KEY_2140")
    monkeypatch.setattr(
        settings, "RESEND_WEBHOOK_SECRET", "SENTINEL_RESEND_WEBHOOK_SECRET_2140"
    )
    monkeypatch.setattr(
        settings, "RESEND_MARKETING_API_KEY", "SENTINEL_MARKETING_RESEND_KEY_2140"
    )
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "SENTINEL_SMTP_PASSWORD_2140")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "SENTINEL_OPENAI_API_KEY_2140")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "SENTINEL_ANTHROPIC_API_KEY_2140")
    monkeypatch.setattr(
        settings, "OPENROUTER_API_KEY", "SENTINEL_OPENROUTER_API_KEY_2140"
    )
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "SENTINEL_GEMINI_API_KEY_2140")
    oauth_settings = {
        "GITHUB_CLIENT_ID": "SENTINEL_GITHUB_CLIENT_ID_2140",
        "GITHUB_CLIENT_SECRET": "SENTINEL_GITHUB_CLIENT_SECRET_2140",
        "GITHUB_OAUTH_REDIRECT_URI": "https://latexy.example/github/callback",
        "DROPBOX_APP_KEY": "SENTINEL_DROPBOX_APP_KEY_2140",
        "DROPBOX_APP_SECRET": "SENTINEL_DROPBOX_APP_SECRET_2140",
        "DROPBOX_REDIRECT_URI": "https://latexy.example/dropbox/callback",
        "GOOGLE_DRIVE_CLIENT_ID": "SENTINEL_GOOGLE_DRIVE_CLIENT_ID_2140",
        "GOOGLE_DRIVE_CLIENT_SECRET": "SENTINEL_GOOGLE_DRIVE_CLIENT_SECRET_2140",
        "GOOGLE_DRIVE_REDIRECT_URI": "https://latexy.example/google-drive/callback",
        "ZOTERO_CLIENT_KEY": "SENTINEL_ZOTERO_CLIENT_KEY_2140",
        "ZOTERO_CLIENT_SECRET": "SENTINEL_ZOTERO_CLIENT_SECRET_2140",
        "ZOTERO_REDIRECT_URI": "https://latexy.example/zotero/callback",
        "MENDELEY_CLIENT_ID": "SENTINEL_MENDELEY_CLIENT_ID_2140",
        "MENDELEY_CLIENT_SECRET": "SENTINEL_MENDELEY_CLIENT_SECRET_2140",
        "MENDELEY_REDIRECT_URI": "https://latexy.example/mendeley/callback",
    }
    for field, value in oauth_settings.items():
        monkeypatch.setattr(settings, field, value)
    monkeypatch.setattr(settings, "API_KEY_ENCRYPTION_KEY", "SENTINEL_ENCRYPTION_KEY_2140")
    monkeypatch.setattr(settings, "DATABASE_URL", "SENTINEL_DB_URL_2140")
    monkeypatch.setattr(settings, "REDIS_URL", "SENTINEL_REDIS_URL_2140")
    monkeypatch.setattr(settings, "REDIS_CACHE_URL", "SENTINEL_REDIS_CACHE_URL_2140")
    monkeypatch.setattr(settings, "REDIS_PASSWORD", "SENTINEL_REDIS_PASSWORD_2140")
    monkeypatch.setattr(settings, "MINIO_ACCESS_KEY", "SENTINEL_MINIO_ACCESS_KEY_2140")
    monkeypatch.setattr(settings, "MINIO_SECRET_KEY", "SENTINEL_MINIO_SECRET_KEY_2140")
    monkeypatch.setattr(settings, "MINIO_BUCKET", "test_cred_health_bucket")

    await _insert_billing_event(
        db_session,
        status="failed",
        received_at=datetime.now(timezone.utc),
        last_error="SENTINEL_RAW_PROVIDER_ERROR_2140",
    )
    await _insert_user_key(
        db_session,
        user_id=(await _create_user(db_session))[0],
        provider="openai",
        encrypted_key="SENTINEL_BYOK_CIPHERTEXT_2140",
        key_name="SENTINEL_BYOK_KEY_NAME_2140",
    )

    response, body = await _get_health(client, db_session)
    assert response.status_code == 200
    _assert_no_sentinels(response.text)
    _assert_no_sentinels(caplog.text)
    assert _collect_keys(body).isdisjoint(FORBIDDEN_RESPONSE_KEYS)
    # Every provider row uses the fixed allowlisted key set.
    expected_row_keys = {
        "provider",
        "display_name",
        "category",
        "configured",
        "mode",
        "status",
        "components",
        "missing_components",
        "last_successful_validation",
        "last_validation_source",
        "last_validation_failure",
        "recent_failure_count",
        "failure_classes",
        "usage_evidence",
        "webhook_verification",
        "rotation",
        "invalid_rotation_metadata",
        "invalid_expiry_metadata",
    }
    for row in body["providers"]:
        assert set(row.keys()) == expected_row_keys
        for component in row["components"]:
            assert set(component.keys()) == {"name", "configured"}
        assert set(row["usage_evidence"].keys()) == {
            "available",
            "window_days",
            "success_count",
            "error_count",
            "error_classes",
            "note",
        }
        assert set(row["webhook_verification"].keys()) == {
            "status",
            "configured",
            "last_verified_at",
        }
        assert set(row["rotation"].keys()) == {
            "rotated_at",
            "key_age_days",
            "rotation_due_at",
            "rotation_due",
            "rotation_status",
            "rotation_source",
            "max_age_days",
            "expires_at",
            "expired",
        }


async def test_credential_alert_signals_gated_and_redacted(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    now = datetime.now(timezone.utc)

    local_signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    assert local_signals == []

    # Durable alert integration: local/test defaults do not open credential alerts.
    async def healthy_redis_snapshot():
        return RedisCapacitySnapshot(
            provider="upstash",
            status="ok",
            configured=True,
            monthly_requests=1,
            request_limit=1000,
            utilization_ratio=0.01,
        )

    monkeypatch.setattr(redis_capacity_service, "snapshot", healthy_redis_snapshot)
    signals = await admin_alert_service.collect_signals(db_session, now)
    assert not any(signal["kind"].startswith("credentials.") for signal in signals)

    monkeypatch.setattr(settings, "BILLING_MODE", "required")
    required_signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    missing = next(
        signal
        for signal in required_signals
        if signal["dedupe_key"] == "credentials.missing"
    )
    assert missing["severity"] == "critical"
    assert missing["payload"]["providers"] == ["dodo"]
    assert missing["payload"]["statuses"] == {"dodo": "missing"}
    assert missing["payload"]["count"] == 1

    signals = await admin_alert_service.collect_signals(db_session, now)
    assert any(
        signal["dedupe_key"] == "credentials.missing" for signal in signals
    )

    monkeypatch.setattr(settings, "BILLING_MODE", "auto")
    monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    email_signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    missing = next(
        signal
        for signal in email_signals
        if signal["dedupe_key"] == "credentials.missing"
    )
    assert missing["payload"]["providers"] == ["resend"]

    monkeypatch.setattr(settings, "EMAIL_ENABLED", False)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    prod_signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    missing = next(
        signal
        for signal in prod_signals
        if signal["dedupe_key"] == "credentials.missing"
    )
    assert missing["payload"]["providers"] == ["openai"]
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")

    monkeypatch.setattr(settings, "OPENAI_API_KEY", "SENTINEL_OPENAI_API_KEY_2140")
    monkeypatch.setattr(
        settings,
        "CREDENTIAL_ROTATED_AT",
        json.dumps({"openai": (now - timedelta(days=120)).isoformat()}),
    )
    rotation_signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    rotation = next(
        signal
        for signal in rotation_signals
        if signal["dedupe_key"] == "credentials.rotation_due"
    )
    assert rotation["payload"] == {
        "providers": ["openai"],
        "count": 1,
        "max_age_days": 90,
    }

    monkeypatch.setattr(
        settings,
        "CREDENTIAL_EXPIRES_AT",
        json.dumps({"openai": (now - timedelta(days=1)).isoformat()}),
    )
    expired_signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    expired = next(
        signal
        for signal in expired_signals
        if signal["dedupe_key"] == "credentials.expired"
    )
    assert expired["severity"] == "critical"
    assert expired["payload"] == {"providers": ["openai"], "count": 1}
    serialized = json.dumps(expired_signals)
    _assert_no_sentinels(serialized)

    monkeypatch.setattr(settings, "CREDENTIAL_ROTATED_AT", "{}")
    monkeypatch.setattr(settings, "CREDENTIAL_EXPIRES_AT", "{}")
    monkeypatch.setattr(settings, "DODO_MODE", "live")
    monkeypatch.setattr(settings, "DODO_LIVE_API_KEY", "SENTINEL_DODO_LIVE_API_KEY_2140")
    monkeypatch.setattr(
        settings, "DODO_LIVE_WEBHOOK_KEY", "SENTINEL_DODO_LIVE_WEBHOOK_KEY_2140"
    )
    await _insert_billing_event(
        db_session,
        status="failed",
        received_at=now - timedelta(minutes=10),
        last_error="SENTINEL_RAW_PROVIDER_ERROR_2140",
    )
    invalid_signals = await credential_health_service.credential_alert_signals(
        db_session, now=now
    )
    # Dodo handler failures belong to billing.webhook_failures, never to
    # credentials.invalid, so the two alert rules cannot double-alert.
    assert not any(
        signal["dedupe_key"] == "credentials.invalid"
        for signal in invalid_signals
    )
    collected = await admin_alert_service.collect_signals(db_session, now)
    kinds = {signal["dedupe_key"] for signal in collected}
    assert "billing.webhook_failures" in kinds
    assert "credentials.invalid" not in kinds
    _assert_no_sentinels(json.dumps(invalid_signals))
    _assert_no_sentinels(json.dumps(collected))


async def test_credential_alerts_update_repeated_evaluation_with_runbook(
    db_session: AsyncSession, monkeypatch
):
    monkeypatch.setattr(settings, "BILLING_MODE", "required")
    now = datetime.now(timezone.utc)
    await admin_alert_service.evaluate_alerts(db_session, now=now)
    row = (
        await db_session.execute(
            text(
                "SELECT runbook_url, occurrence_count, last_seen_at FROM admin_alerts "
                "WHERE dedupe_key = 'credentials.missing' AND state = 'open'"
            )
        )
    ).one()
    assert row.runbook_url
    first_count = int(row.occurrence_count)
    second = await admin_alert_service.evaluate_alerts(
        db_session, now=now + timedelta(minutes=1)
    )
    assert second["updated"] >= 1
    updated = (
        await db_session.execute(
            text(
                "SELECT runbook_url, occurrence_count FROM admin_alerts "
                "WHERE dedupe_key = 'credentials.missing' AND state = 'open'"
            )
        )
    ).one()
    assert updated.runbook_url == row.runbook_url
    assert int(updated.occurrence_count) >= first_count + 1
