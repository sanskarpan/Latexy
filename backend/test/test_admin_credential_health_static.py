"""Static and pure-helper checks for admin credential health metadata.

Runs without Postgres or Redis (``SKIP_INFRA_CHECK=1``); DB-backed endpoint
tests live in ``test_admin_credential_health.py`` and run in CI infrastructure.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.services import credential_health_service as service

BACKEND_DIR = Path(__file__).resolve().parent.parent

SENTINELS = [
    "STATIC_SENTINEL_GITHUB_ID_2140",
    "STATIC_SENTINEL_GITHUB_SECRET_2140",
    "STATIC_SENTINEL_DROPBOX_KEY_2140",
    "STATIC_SENTINEL_DROPBOX_SECRET_2140",
    "STATIC_SENTINEL_DB_URL_2140",
    "STATIC_SENTINEL_REDIS_URL_2140",
    "STATIC_SENTINEL_REDIS_CACHE_2140",
    "STATIC_SENTINEL_REDIS_PASSWORD_2140",
    "STATIC_SENTINEL_MINIO_ACCESS_2140",
    "STATIC_SENTINEL_MINIO_SECRET_2140",
    "STATIC_SENTINEL_ENCRYPTION_KEY_2140",
]

FORBIDDEN_KEYS = {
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
    "api_key",
}


def _keys(value):
    found = set()
    if isinstance(value, dict):
        for key, item in value.items():
            found.add(str(key))
            found.update(_keys(item))
    elif isinstance(value, list):
        for item in value:
            found.update(_keys(item))
    return found


def test_rotation_metadata_unknown_ok_due_and_expired():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    unknown = service._rotation_metadata(
        "dodo",
        now=now,
        rotated_at_map={},
        expires_at_map={},
        max_age_days=90,
    )
    assert unknown["rotated_at"] is None
    assert unknown["key_age_days"] is None
    assert unknown["rotation_due_at"] is None
    assert unknown["rotation_due"] is False
    assert unknown["rotation_status"] == "unknown"
    assert unknown["rotation_source"] == "unknown"
    assert unknown["expired"] is False

    fresh = service._rotation_metadata(
        "dodo",
        now=now,
        rotated_at_map={"dodo": now - timedelta(days=10)},
        expires_at_map={},
        max_age_days=90,
    )
    assert fresh["key_age_days"] == 10
    assert fresh["rotation_status"] == "ok"
    assert fresh["rotation_due"] is False
    assert fresh["rotation_source"] == "operator_metadata"
    assert fresh["rotation_due_at"] == (now + timedelta(days=80)).isoformat()

    due = service._rotation_metadata(
        "dodo",
        now=now,
        rotated_at_map={"dodo": now - timedelta(days=90)},
        expires_at_map={},
        max_age_days=90,
    )
    assert due["rotation_status"] == "rotation_due"
    assert due["rotation_due"] is True

    expired = service._rotation_metadata(
        "dodo",
        now=now,
        rotated_at_map={"dodo": now - timedelta(days=10)},
        expires_at_map={"dodo": now - timedelta(days=1)},
        max_age_days=90,
    )
    assert expired["expired"] is True
    assert expired["rotation_status"] == "expired"
    assert expired["expires_at"] is not None


def test_parse_provider_time_map_is_strict_and_never_echoes_values():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    parsed = service._parse_provider_time_map(
        json.dumps(
            {
                "dodo": "2026-01-01",
                "openai": "2026-01-02T03:04:05Z",
                "not_a_provider": "2026-01-01",
                "resend": "not-a-date",
                "github": 123,
            }
        )
    )
    assert set(parsed) == {"dodo", "openai"}
    assert parsed["dodo"] == datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert parsed["openai"] == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert parsed["dodo"].utcoffset() == timedelta(0)

    assert service._parse_provider_time_map("{not-json") == {}
    assert service._parse_provider_time_map("[]") == {}
    assert service._parse_provider_time_map(None) == {}
    assert service._parse_provider_time_map(now.isoformat()) == {}


def test_oauth_and_infrastructure_rows_redact_all_values(monkeypatch):
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "STATIC_SENTINEL_GITHUB_ID_2140")
    monkeypatch.setattr(
        settings, "GITHUB_CLIENT_SECRET", "STATIC_SENTINEL_GITHUB_SECRET_2140"
    )
    monkeypatch.setattr(
        settings, "GITHUB_OAUTH_REDIRECT_URI", "https://latexy.example/github/callback"
    )
    monkeypatch.setattr(settings, "DROPBOX_APP_KEY", "STATIC_SENTINEL_DROPBOX_KEY_2140")
    monkeypatch.setattr(
        settings, "DROPBOX_APP_SECRET", "STATIC_SENTINEL_DROPBOX_SECRET_2140"
    )
    monkeypatch.setattr(
        settings, "DROPBOX_REDIRECT_URI", "https://latexy.example/dropbox/callback"
    )
    monkeypatch.setattr(settings, "DATABASE_URL", "STATIC_SENTINEL_DB_URL_2140")
    monkeypatch.setattr(settings, "REDIS_URL", "STATIC_SENTINEL_REDIS_URL_2140")
    monkeypatch.setattr(
        settings, "REDIS_CACHE_URL", "STATIC_SENTINEL_REDIS_CACHE_2140"
    )
    monkeypatch.setattr(
        settings, "REDIS_PASSWORD", "STATIC_SENTINEL_REDIS_PASSWORD_2140"
    )
    monkeypatch.setattr(
        settings, "MINIO_ACCESS_KEY", "STATIC_SENTINEL_MINIO_ACCESS_2140"
    )
    monkeypatch.setattr(
        settings, "MINIO_SECRET_KEY", "STATIC_SENTINEL_MINIO_SECRET_2140"
    )
    monkeypatch.setattr(settings, "MINIO_BUCKET", "static-sentinel-bucket")
    monkeypatch.setattr(
        settings, "API_KEY_ENCRYPTION_KEY", "STATIC_SENTINEL_ENCRYPTION_KEY_2140"
    )

    rows = service._oauth_rows(
        now=now, rotated_at_map={}, expires_at_map={}, max_age_days=90
    ) + service._infra_rows(
        now=now, rotated_at_map={}, expires_at_map={}, max_age_days=90
    )
    serialized = json.dumps(rows)
    for sentinel in SENTINELS:
        assert sentinel not in serialized
    assert "static-sentinel-bucket" not in serialized
    by_provider = {row["provider"]: row for row in rows}
    assert by_provider["github"]["configured"] is True
    assert by_provider["github"]["status"] == "ok"
    assert by_provider["dropbox"]["configured"] is True
    assert by_provider["database"]["configured"] is True
    assert by_provider["redis"]["configured"] is True
    assert by_provider["storage"]["configured"] is True
    assert by_provider["api_key_encryption"]["configured"] is True
    for row in rows:
        assert row["mode"] == "not_applicable"
        assert row["status"] in service.ALLOWED_STATUSES
        assert row["rotation"]["key_age_days"] is None
        assert row["rotation"]["rotation_status"] == "unknown"
        assert row["last_successful_validation"] is None
        assert row["last_validation_source"] == "none"
        for component in row["components"]:
            assert set(component) == {"name", "configured"}
            assert isinstance(component["configured"], bool)
    assert _keys(rows).isdisjoint(FORBIDDEN_KEYS)


def test_provider_row_enforces_allowlists_and_fixed_keys():
    row = service._provider_row(
        provider="dodo",
        category="billing",
        configured=True,
        mode="invalid-mode",
        status="invalid-status",
        components=[{"name": "api_key", "configured": True}],
        last_successful_validation=None,
        last_validation_source="invalid-source",
        last_validation_failure=None,
        recent_failure_count=999,
        failure_classes=[{"class": "webhook_failure", "count": 999}],
        webhook_verification={
            "status": "bogus",
            "configured": False,
            "last_verified_at": None,
        },
        rotation=service._rotation_metadata(
            "dodo",
            now=datetime(2026, 6, 1, tzinfo=timezone.utc),
            rotated_at_map={},
            expires_at_map={},
            max_age_days=90,
        ),
    )
    assert row["mode"] == "not_applicable"
    assert row["status"] == "unknown"
    assert row["last_validation_source"] == "none"
    assert row["recent_failure_count"] == service.MAX_EVIDENCE_COUNT
    assert row["webhook_verification"]["status"] == "not_applicable"
    assert set(row) == {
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
        "webhook_verification",
        "rotation",
    }


def test_rotation_settings_are_defaulted_and_bounded():
    data = Settings.model_fields
    assert data["CREDENTIAL_ROTATED_AT"].default == "{}"
    assert data["CREDENTIAL_EXPIRES_AT"].default == "{}"
    assert data["CREDENTIAL_ROTATION_MAX_AGE_DAYS"].default == 90
    with pytest.raises(ValidationError):
        Settings(_env_file=None, CREDENTIAL_ROTATION_MAX_AGE_DAYS=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, CREDENTIAL_ROTATION_MAX_AGE_DAYS=3651)


def test_route_source_requires_admin_and_is_registered():
    routes_source = (BACKEND_DIR / "app" / "api" / "routes.py").read_text(
        encoding="utf-8"
    )
    route_source = (
        BACKEND_DIR / "app" / "api" / "admin_credential_health_routes.py"
    ).read_text(encoding="utf-8")
    service_source = (
        BACKEND_DIR / "app" / "services" / "credential_health_service.py"
    ).read_text(encoding="utf-8")
    alert_source = (
        BACKEND_DIR / "app" / "services" / "admin_alert_service.py"
    ).read_text(encoding="utf-8")

    assert "admin_credential_health_router" in routes_source
    assert "router.include_router(admin_credential_health_router)" in routes_source
    assert 'prefix="/admin/credentials"' in route_source
    assert '@router.get("/health")' in route_source
    assert "Depends(require_admin_actor)" in route_source
    assert "credential_alert_signals" in alert_source
    assert '("credentials.health", credential_health)' in alert_source

    # The service never selects key material, ciphertext, key names, payloads,
    # raw provider errors or user identifiers.
    for forbidden in (
        "UserAPIKey.encrypted_key",
        "UserAPIKey.key_name",
        "UserAPIKey.key_prefix",
        "last_error",
        "recipient_hash",
        "recipient_email",
        "payload_sha256",
        "logger.",
    ):
        assert forbidden not in service_source
