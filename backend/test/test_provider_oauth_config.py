"""Provider OAuth boot validation and read-only configuration status (GE-01, #2320)."""

from __future__ import annotations

from app.core.config import settings


def _clear_provider_env(monkeypatch):
    for name in (
        "GOOGLE_DRIVE_CLIENT_ID",
        "GOOGLE_DRIVE_CLIENT_SECRET",
        "GOOGLE_DRIVE_REDIRECT_URI",
        "GITHUB_CLIENT_ID",
        "GITHUB_CLIENT_SECRET",
        "GITHUB_OAUTH_REDIRECT_URI",
        "DROPBOX_APP_KEY",
        "DROPBOX_APP_SECRET",
        "DROPBOX_REDIRECT_URI",
        "ZOTERO_CLIENT_KEY",
        "ZOTERO_CLIENT_SECRET",
        "ZOTERO_REDIRECT_URI",
        "MENDELEY_CLIENT_ID",
        "MENDELEY_CLIENT_SECRET",
        "MENDELEY_REDIRECT_URI",
        "FRONTEND_URL",
    ):
        monkeypatch.setattr(settings, name, "" if name != "FRONTEND_URL" else "https://latexy.xyz")


def test_unconfigured_providers_do_not_block_boot(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    # Localhost callback defaults are ignored while no credentials are present.
    assert settings.provider_oauth_configuration_errors() == []


def test_configured_provider_without_callback_fails_boot(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "ZOTERO_CLIENT_KEY", "consumer-key")
    monkeypatch.setattr(settings, "ZOTERO_CLIENT_SECRET", "consumer-secret")
    monkeypatch.setattr(settings, "ZOTERO_REDIRECT_URI", "")

    errors = settings.provider_oauth_configuration_errors()
    assert any("zotero" in error and "missing" in error for error in errors)
    try:
        settings.validate_provider_oauth_configuration()
    except ValueError as exc:
        assert "zotero" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("production boot must reject a provider without a callback")


def test_configured_provider_with_localhost_callback_fails_boot(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "client-id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(settings, "GITHUB_OAUTH_REDIRECT_URI", "http://localhost:8030/github/callback")

    errors = settings.provider_oauth_configuration_errors()
    assert any("github" in error and "local" in error for error in errors)


def test_valid_provider_configuration_passes_and_hides_secrets(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "MENDELEY_CLIENT_ID", "client-id")
    monkeypatch.setattr(settings, "MENDELEY_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(settings, "MENDELEY_REDIRECT_URI", "https://api.latexy.xyz/mendeley/callback")
    monkeypatch.setattr(settings, "FRONTEND_URL", "https://latexy.xyz")

    assert settings.provider_oauth_configuration_errors() == []
    status = settings.provider_oauth_configuration()["mendeley"]
    assert status["status"] == "configured"
    assert status["callback_host"] == "api.latexy.xyz"
    serialized = repr(status)
    assert "client-secret" not in serialized
    assert "client-id" not in serialized


def test_partial_credentials_fail_boot(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "DROPBOX_APP_KEY", "key-only")
    monkeypatch.setattr(settings, "DROPBOX_APP_SECRET", "")
    monkeypatch.setattr(settings, "DROPBOX_REDIRECT_URI", "https://api.latexy.xyz/dropbox/callback")

    errors = settings.provider_oauth_configuration_errors()
    assert any("dropbox" in error and "partially" in error for error in errors)


def test_development_environment_does_not_enforce_production_callbacks(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "client-id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(settings, "GITHUB_OAUTH_REDIRECT_URI", "http://localhost:8030/github/callback")

    assert settings.provider_oauth_configuration_errors() == []
    assert settings.provider_oauth_configuration()["github"]["status"] == "configured"


def _configured_zotero(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "ZOTERO_CLIENT_KEY", "consumer-key")
    monkeypatch.setattr(settings, "ZOTERO_CLIENT_SECRET", "consumer-secret")
    monkeypatch.setattr(settings, "ZOTERO_REDIRECT_URI", "https://api.latexy.xyz/zotero/callback")


def test_configured_provider_with_empty_frontend_url_fails_boot(monkeypatch):
    _configured_zotero(monkeypatch)
    monkeypatch.setattr(settings, "FRONTEND_URL", "")

    errors = settings.provider_oauth_configuration_errors()
    assert any("FRONTEND_URL" in error and "absolute" in error for error in errors)


def test_configured_provider_with_relative_frontend_url_fails_boot(monkeypatch):
    _configured_zotero(monkeypatch)
    monkeypatch.setattr(settings, "FRONTEND_URL", "/settings")

    errors = settings.provider_oauth_configuration_errors()
    assert any("FRONTEND_URL" in error and "absolute" in error for error in errors)


def test_configured_provider_with_localhost_frontend_url_fails_boot(monkeypatch):
    _configured_zotero(monkeypatch)
    monkeypatch.setattr(settings, "FRONTEND_URL", "http://localhost:5180")

    errors = settings.provider_oauth_configuration_errors()
    assert any("FRONTEND_URL" in error and "localhost" in error for error in errors)
