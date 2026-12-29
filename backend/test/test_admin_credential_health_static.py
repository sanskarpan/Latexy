"""Static and pure-helper checks for admin credential health metadata.

Runs without Postgres or Redis (``SKIP_INFRA_CHECK=1``); DB-backed endpoint
tests live in ``test_admin_credential_health.py`` and run in CI infrastructure.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.services import credential_health_service as service

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent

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

    detail = service._parse_provider_time_map_detail(
        json.dumps(
            {
                "dodo": "2026-01-01",
                "resend": "not-a-date",
                "unexpected_provider": "2026-01-01",
            }
        )
    )
    assert detail["invalid"] is True
    assert detail["global_invalid"] is False
    assert detail["invalid_providers"] == {"resend"}
    assert set(detail["values"]) == {"dodo"}
    assert "not-a-date" not in json.dumps(detail, default=str)
    assert "unexpected_provider" not in json.dumps(detail, default=str)
    assert service._parse_provider_time_map_detail("").get("invalid") is False
    assert service._parse_provider_time_map_detail("{not-json")["global_invalid"] is True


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

    empty_detail = service._parse_provider_time_map_detail("{}")
    rows = service._oauth_rows(
        now=now,
        rotation_detail=empty_detail,
        expiry_detail=empty_detail,
        max_age_days=90,
    ) + service._infra_rows(
        now=now,
        rotation_detail=empty_detail,
        expiry_detail=empty_detail,
        max_age_days=90,
    )
    serialized = json.dumps(rows)
    for sentinel in SENTINELS:
        assert sentinel not in serialized
    assert "static-sentinel-bucket" not in serialized
    by_provider = {row["provider"]: row for row in rows}
    assert by_provider["github"]["configured"] is True
    assert by_provider["github"]["status"] == "configured_unverified"
    assert by_provider["dropbox"]["configured"] is True
    assert by_provider["dropbox"]["status"] == "configured_unverified"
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
        assert row["usage_evidence"]["available"] is False
        assert row["usage_evidence"]["window_days"] == 30
        assert row["invalid_rotation_metadata"] is False
        assert row["invalid_expiry_metadata"] is False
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
        usage_evidence=service._usage_evidence(
            available=True,
            success_count=999,
            error_count=999,
            error_classes=[{"class": "rate_limit", "count": 999}],
            note="informational only",
        ),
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
        invalid_rotation_metadata=True,
        invalid_expiry_metadata=True,
    )
    assert row["mode"] == "not_applicable"
    assert row["status"] == "unknown"
    assert row["last_validation_source"] == "none"
    assert row["recent_failure_count"] == service.MAX_EVIDENCE_COUNT
    assert row["failure_classes"] == [
        {"class": "webhook_failure", "count": service.MAX_EVIDENCE_COUNT}
    ]
    assert row["usage_evidence"]["success_count"] == service.MAX_EVIDENCE_COUNT
    assert row["usage_evidence"]["error_count"] == service.MAX_EVIDENCE_COUNT
    assert row["usage_evidence"]["error_classes"] == [
        {"class": "rate_limit", "count": service.MAX_EVIDENCE_COUNT}
    ]
    assert row["invalid_rotation_metadata"] is True
    assert row["invalid_expiry_metadata"] is True
    assert row["webhook_verification"]["status"] == "not_applicable"
    assert "failed" not in service.ALLOWED_WEBHOOK_STATUSES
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
        "usage_evidence",
        "webhook_verification",
        "rotation",
        "invalid_rotation_metadata",
        "invalid_expiry_metadata",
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

    api_key_source = (
        BACKEND_DIR / "app" / "services" / "api_key_service.py"
    ).read_text(encoding="utf-8")
    assert "existing.created_at = updated_at" in api_key_source
    assert "created_at=created_at" in api_key_source


def test_finalize_status_keeps_expiry_and_rotation_visible():
    rotation_due = {
        "expired": False,
        "rotation_due": True,
        "rotation_status": "rotation_due",
    }
    expired = {"expired": True, "rotation_due": True, "rotation_status": "expired"}
    assert service._finalize_status("incomplete", expired) == "expired"
    assert service._finalize_status("missing", expired) == "missing"
    assert service._finalize_status("configured_unverified", rotation_due) == "rotation_due"
    assert service._finalize_status("incomplete", rotation_due) == "incomplete"
    assert service._finalize_status("validation_failed", rotation_due) == "validation_failed"
    assert service._finalize_status("validation_failed", expired) == "expired"


def test_alert_signals_read_expiry_rotation_and_invalid_metadata_independently(
    monkeypatch,
):
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "BILLING_MODE", "auto")
    monkeypatch.setattr(settings, "EMAIL_ENABLED", False)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    base_row = {
        "provider": "dodo",
        "status": "validation_failed",
        "configured": True,
        "invalid_rotation_metadata": True,
        "invalid_expiry_metadata": False,
        "rotation": {
            "expired": False,
            "rotation_due": True,
            "rotation_status": "rotation_due",
        },
    }
    expired_incomplete = {
        "provider": "resend",
        "status": "incomplete",
        "configured": False,
        "invalid_rotation_metadata": False,
        "invalid_expiry_metadata": True,
        "rotation": {
            "expired": True,
            "rotation_due": True,
            "rotation_status": "expired",
        },
    }

    async def fake_provider_rows(db, *, now):
        return [base_row, expired_incomplete], 90, {
            "invalid_rotation_metadata": True,
            "invalid_expiry_metadata": True,
        }

    monkeypatch.setattr(service, "_provider_rows", fake_provider_rows)
    signals = asyncio.run(service.credential_alert_signals(None, now=now))
    by_key = {signal["dedupe_key"]: signal for signal in signals}
    assert by_key["credentials.invalid"]["payload"]["providers"] == ["dodo"]
    assert by_key["credentials.rotation_due"]["payload"]["providers"] == ["dodo"]
    assert by_key["credentials.expired"]["payload"]["providers"] == ["resend"]
    metadata = by_key["credentials.metadata_invalid"]
    assert metadata["payload"]["invalid_rotation_metadata"] is True
    assert metadata["payload"]["invalid_expiry_metadata"] is True
    assert metadata["payload"]["providers"] == ["dodo", "resend"]
    assert metadata["payload"]["count"] == 2


def test_credential_rotation_env_is_wired_into_production_runtimes():
    compose = (REPO_DIR / "docker-compose.prod.yml").read_text(encoding="utf-8")
    for variable in (
        "CREDENTIAL_ROTATED_AT",
        "CREDENTIAL_EXPIRES_AT",
        "CREDENTIAL_ROTATION_MAX_AGE_DAYS",
    ):
        assert compose.count(f"{variable}=") >= 3
    for example_path in (
        REPO_DIR / ".env.production.example",
        BACKEND_DIR / ".env.example",
    ):
        example = example_path.read_text(encoding="utf-8")
        assert "CREDENTIAL_ROTATED_AT=" in example
        assert "CREDENTIAL_EXPIRES_AT=" in example
        assert "CREDENTIAL_ROTATION_MAX_AGE_DAYS=" in example

    config_map = (REPO_DIR / "k8s" / "namespace.yaml").read_text(encoding="utf-8")
    assert "credential-rotated-at:" in config_map
    assert "credential-expires-at:" in config_map
    assert "credential-rotation-max-age-days:" in config_map

    backend_deployment = (
        REPO_DIR / "k8s" / "backend" / "deployment.yaml"
    ).read_text(encoding="utf-8")
    assert backend_deployment.count("CREDENTIAL_ROTATED_AT") >= 1
    assert backend_deployment.count("CREDENTIAL_EXPIRES_AT") >= 1
    assert backend_deployment.count("CREDENTIAL_ROTATION_MAX_AGE_DAYS") >= 1

    celery = (
        REPO_DIR / "k8s" / "celery" / "celery-worker.yaml"
    ).read_text(encoding="utf-8")
    assert celery.count("CREDENTIAL_ROTATED_AT") >= 2
    assert celery.count("CREDENTIAL_EXPIRES_AT") >= 2
    assert celery.count("CREDENTIAL_ROTATION_MAX_AGE_DAYS") >= 2


def test_extreme_rotation_and_expiry_metadata_is_marked_invalid():
    detail = service._parse_provider_time_map_detail(
        json.dumps(
            {
                "dodo": "0001-01-01T00:00:00+01:00",
                "resend": "9999-12-01T00:00:00+00:00",
                "openai": "2026-01-01T00:00:00+00:00",
            }
        )
    )
    assert detail["invalid"] is True
    assert detail["values"] == {
        "openai": datetime(2026, 1, 1, tzinfo=timezone.utc)
    }
    assert detail["invalid_providers"] == {"dodo", "resend"}


def test_incomplete_expired_provider_still_raises_missing_required_alert(monkeypatch):
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "BILLING_MODE", "auto")
    monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    expired_incomplete = {
        "provider": "resend",
        "status": "expired",
        "configured": False,
        "missing_components": ["resend_webhook_secret"],
        "invalid_rotation_metadata": False,
        "invalid_expiry_metadata": False,
        "rotation": {
            "expired": True,
            "rotation_due": True,
            "rotation_status": "expired",
        },
    }

    async def fake_provider_rows(db, *, now):
        return [expired_incomplete], 90, {
            "invalid_rotation_metadata": False,
            "invalid_expiry_metadata": False,
        }

    monkeypatch.setattr(service, "_provider_rows", fake_provider_rows)
    signals = asyncio.run(service.credential_alert_signals(None, now=now))
    by_key = {signal["dedupe_key"]: signal for signal in signals}
    assert by_key["credentials.missing"]["payload"]["providers"] == ["resend"]
    assert by_key["credentials.expired"]["payload"]["providers"] == ["resend"]
    assert "runbook_url" not in by_key["credentials.missing"]


def test_credential_alert_wrapper_adds_runbook_url():
    source = (BACKEND_DIR / "app" / "services" / "admin_alert_service.py").read_text(
        encoding="utf-8"
    )
    assert "return [_signal(**signal) for signal in await credential_alert_signals(db, now=now)]" in source


def test_incomplete_configured_provider_still_raises_missing_alert(monkeypatch):
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "BILLING_MODE", "auto")
    monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    row = {
        "provider": "resend",
        "status": "incomplete",
        "configured": True,
        "missing_components": ["resend_webhook_secret"],
        "invalid_rotation_metadata": False,
        "invalid_expiry_metadata": False,
        "rotation": {
            "expired": False,
            "rotation_due": False,
            "rotation_status": "unknown",
        },
    }

    async def fake_provider_rows(db, *, now):
        return [row], 90, {
            "invalid_rotation_metadata": False,
            "invalid_expiry_metadata": False,
        }

    monkeypatch.setattr(service, "_provider_rows", fake_provider_rows)
    signals = asyncio.run(service.credential_alert_signals(None, now=now))
    by_key = {signal["dedupe_key"]: signal for signal in signals}
    assert by_key["credentials.missing"]["payload"]["providers"] == ["resend"]
