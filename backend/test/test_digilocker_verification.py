"""DigiLocker India identity verification pilot tests (#1343).

All provider interactions use an injected fake HTTP transport. No test makes a
live DigiLocker call or uses real credentials.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import MetaData, Table, delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, settings
from app.database.models import IdentityVerification
from app.services import digilocker_service as service_module
from app.services import gdpr_service
from app.services.digilocker_service import (
    DIGILOCKER_ASSURANCE_LEVEL,
    DIGILOCKER_AUTHORIZE_URL,
    DIGILOCKER_DISCOVERY_URL,
    DIGILOCKER_ISSUER,
    DIGILOCKER_JWKS_URL,
    DIGILOCKER_PROVIDER,
    DIGILOCKER_TOKEN_URL,
    STATE_TTL_SECONDS,
    TICKET_TTL_SECONDS,
    DigiLockerNotConfiguredError,
    DigiLockerService,
    DigiLockerTicketError,
    DigiLockerTicketOwnerError,
    DigiLockerUnavailableError,
    DigiLockerVerificationError,
    hash_identity_subject,
    pkce_code_challenge,
    validate_discovery_document,
    verify_id_token,
)

CLIENT_ID = "latexy-digilocker-test-client"
CLIENT_SECRET = "digilocker-test-client-secret"
REDIRECT_URI = "https://api.latexy.test/identity/digilocker/callback"
FRONTEND_URL = "https://latexy.test"
HMAC_KEY = "0123456789abcdef" * 4
RAW_SUBJECT = "digilocker-subject-raw-identifier-123"
TEST_KID = "digilocker-test-kid"
REVOCATION_URL = f"{DIGILOCKER_ISSUER}/public/oauth2/2/revoke"
VALID_DISCOVERY = {
    "issuer": DIGILOCKER_ISSUER,
    "authorization_endpoint": DIGILOCKER_AUTHORIZE_URL,
    "token_endpoint": DIGILOCKER_TOKEN_URL,
    "jwks_uri": DIGILOCKER_JWKS_URL,
    "revocation_endpoint": REVOCATION_URL,
}


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def other_rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture()
def configured(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "FRONTEND_URL", FRONTEND_URL)
    monkeypatch.setattr(settings, "DIGILOCKER_ENABLED", True)
    monkeypatch.setattr(settings, "DIGILOCKER_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(settings, "DIGILOCKER_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setattr(settings, "DIGILOCKER_REDIRECT_URI", REDIRECT_URI)
    monkeypatch.setattr(settings, "DIGILOCKER_ISSUER", DIGILOCKER_ISSUER)
    monkeypatch.setattr(settings, "DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY", HMAC_KEY)
    return settings


def _jwks(private_key, kid: str = TEST_KID) -> dict:
    public_key = private_key.public_key()
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(public_key))
    jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return {"keys": [jwk]}


def _sign_id_token(
    private_key,
    *,
    kid: str | None = TEST_KID,
    overrides: dict | None = None,
) -> str:
    now = int(time.time())
    claims = {
        "iss": DIGILOCKER_ISSUER,
        "aud": CLIENT_ID,
        "sub": RAW_SUBJECT,
        "iat": now,
        "exp": now + 300,
        "email": "identity-owner@example.invalid",
        "name": "Identity Owner",
    }
    if overrides:
        claims.update(overrides)
    headers = {"typ": "JWT"}
    if kid is not None:
        headers["kid"] = kid
    return jwt.encode(claims, private_key, algorithm="RS256", headers=headers)


class FakeCache:
    def __init__(self):
        self.store: dict[str, object] = {}
        self.ttls: dict[str, int] = {}
        self.get_calls: list[str] = []
        self.pop_calls: list[str] = []

    async def set(self, key, value, ttl=3600):
        self.store[key] = value
        self.ttls[key] = ttl

    async def get(self, key):
        self.get_calls.append(key)
        return self.store.get(key)

    async def pop(self, key):
        self.pop_calls.append(key)
        return self.store.pop(key, None)


class PeekPopCache(FakeCache):
    """Returns a chosen value from pop to exercise ownership rechecks."""

    def __init__(self, pop_value):
        super().__init__()
        self.pop_value = pop_value

    async def pop(self, key):
        self.pop_calls.append(key)
        return self.pop_value


class FakeDigiLockerTransport:
    """Fake official provider; records exact outbound requests."""

    def __init__(
        self,
        *,
        id_token: str | None = None,
        discovery: dict | None = None,
        jwks: dict | None = None,
        token_payload: dict | None = None,
        statuses: dict[str, int] | None = None,
        raise_on: str | None = None,
    ):
        self.id_token = id_token
        self.discovery = VALID_DISCOVERY if discovery is None else discovery
        self.jwks = jwks
        self.token_payload = token_payload
        self.statuses = statuses or {}
        self.raise_on = raise_on
        self.requests: list[dict] = []

    def _response(self, key: str, payload: dict, request: httpx.Request) -> httpx.Response:
        if self.raise_on == key:
            raise httpx.ConnectError("synthetic provider outage", request=request)
        status = self.statuses.get(key, 200)
        return httpx.Response(status, json=payload)

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        form: dict[str, str] = {}
        if request.method == "POST":
            parsed = urllib.parse.parse_qs(request.content.decode("utf-8"))
            form = {key: values[-1] for key, values in parsed.items()}
        self.requests.append(
            {"method": request.method, "url": url, "form": form}
        )
        if request.method == "GET" and url == DIGILOCKER_DISCOVERY_URL:
            return self._response("discovery", self.discovery, request)
        if request.method == "POST" and url == DIGILOCKER_TOKEN_URL:
            payload = self.token_payload
            if payload is None:
                payload = {
                    "access_token": "secret-access-token",
                    "refresh_token": "secret-refresh-token",
                    "id_token": self.id_token,
                    "token_type": "Bearer",
                    "expires_in": 300,
                }
            if self.statuses.get("token", 200) >= 400:
                return httpx.Response(self.statuses["token"], json={"error": "invalid_grant"})
            return self._response("token", payload, request)
        if request.method == "GET" and url == DIGILOCKER_JWKS_URL:
            return self._response("jwks", self.jwks or {"keys": []}, request)
        if request.method == "POST" and url == REVOCATION_URL:
            if self.raise_on == "revoke":
                raise httpx.ConnectError("synthetic revoke outage", request=request)
            return httpx.Response(self.statuses.get("revoke", 200), json={})
        return httpx.Response(404, json={"error": "not_found"})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def forms_for(self, url: str) -> list[dict[str, str]]:
        return [item["form"] for item in self.requests if item["url"] == url]


def _service_with_transport(monkeypatch, transport: FakeDigiLockerTransport) -> DigiLockerService:
    service = DigiLockerService(transport=transport.transport())
    monkeypatch.setattr(service_module, "digilocker_service", service)
    return service


async def _seed_ticket(cache: FakeCache, *, user_id: str, code: str = "auth-code-1") -> str:
    ticket = "ticket-1"
    await cache.set(
        f"digilocker:complete:{ticket}",
        {"user_id": user_id, "code": code, "code_verifier": "verifier-1"},
        ttl=TICKET_TTL_SECONDS,
    )
    return ticket


# ── Configuration ────────────────────────────────────────────────────────────


class TestConfiguration:
    def test_disabled_by_default_and_secrets_hidden_from_repr(self, monkeypatch):
        assert Settings.model_fields["DIGILOCKER_ENABLED"].default is False
        assert Settings.model_fields["DIGILOCKER_CLIENT_SECRET"].repr is False
        assert Settings.model_fields["DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY"].repr is False
        monkeypatch.setattr(settings, "DIGILOCKER_ENABLED", False)
        monkeypatch.setattr(settings, "DIGILOCKER_CLIENT_ID", "partial")
        monkeypatch.setattr(settings, "DIGILOCKER_CLIENT_SECRET", "partial-secret")
        monkeypatch.setattr(settings, "DIGILOCKER_REDIRECT_URI", "")
        assert settings.digilocker_configuration_errors() == []
        assert settings.digilocker_is_configured() is False

    def test_valid_enabled_config_passes_and_hides_secrets(self, configured):
        assert configured.digilocker_configuration_errors() == []
        assert configured.digilocker_is_configured() is True
        rendered = repr(configured)
        assert CLIENT_SECRET not in rendered
        assert HMAC_KEY not in rendered

    def test_settings_construction_rejects_enabled_incomplete_config(self, monkeypatch):
        monkeypatch.setenv("SKIP_ENV_VALIDATION", "true")
        with pytest.raises(ValueError, match="DigiLocker configuration is incomplete or insecure"):
            Settings(
                _env_file=None,
                ENVIRONMENT="test",
                DIGILOCKER_ENABLED=True,
                DIGILOCKER_CLIENT_ID="",
                DIGILOCKER_CLIENT_SECRET="",
                DIGILOCKER_REDIRECT_URI="",
                DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY="",
            )

    def test_incomplete_enabled_config_fails_closed(self, monkeypatch):
        monkeypatch.setattr(settings, "ENVIRONMENT", "test")
        monkeypatch.setattr(settings, "FRONTEND_URL", FRONTEND_URL)
        monkeypatch.setattr(settings, "DIGILOCKER_ENABLED", True)
        monkeypatch.setattr(settings, "DIGILOCKER_CLIENT_ID", "")
        monkeypatch.setattr(settings, "DIGILOCKER_CLIENT_SECRET", "")
        monkeypatch.setattr(settings, "DIGILOCKER_REDIRECT_URI", "")
        monkeypatch.setattr(settings, "DIGILOCKER_ISSUER", DIGILOCKER_ISSUER)
        monkeypatch.setattr(settings, "DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY", "")
        errors = settings.digilocker_configuration_errors()
        assert any("CLIENT_ID" in item for item in errors)
        assert any("CLIENT_SECRET" in item for item in errors)
        assert any("REDIRECT_URI" in item for item in errors)
        assert any("HMAC_KEY" in item for item in errors)
        assert settings.digilocker_is_configured() is False
        with pytest.raises(ValueError, match="DigiLocker configuration is incomplete or insecure"):
            settings.validate_digilocker_configuration()

    def test_placeholder_and_short_hmac_key_fail(self, configured, monkeypatch):
        monkeypatch.setattr(settings, "DIGILOCKER_CLIENT_SECRET", "change-me-placeholder")
        monkeypatch.setattr(settings, "DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY", "too-short")
        errors = settings.digilocker_configuration_errors()
        assert any("CLIENT_SECRET" in item and "placeholder" in item for item in errors)
        assert any("HMAC_KEY" in item and "32" in item for item in errors)

    def test_issuer_must_be_pinned_to_official_host(self, configured, monkeypatch):
        for value in (
            "https://evil.example",
            "https://digilocker.meripehchaan.gov.in.evil.example",
            "http://digilocker.meripehchaan.gov.in",
            "https://digilocker.meripehchaan.gov.in/public/oauth2/1/authorize",
        ):
            monkeypatch.setattr(settings, "DIGILOCKER_ISSUER", value)
            errors = settings.digilocker_configuration_errors()
            assert any("DIGILOCKER_ISSUER" in item for item in errors)
            assert value not in " ".join(errors)

    def test_production_rejects_insecure_redirect_and_frontend(self, configured, monkeypatch):
        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        monkeypatch.setattr(settings, "DIGILOCKER_REDIRECT_URI", "http://localhost:8030/identity/digilocker/callback")
        monkeypatch.setattr(settings, "FRONTEND_URL", "http://localhost:5180")
        errors = settings.digilocker_configuration_errors()
        assert any("DIGILOCKER_REDIRECT_URI" in item and "production" in item for item in errors)
        assert any("FRONTEND_URL" in item and "localhost" in item for item in errors)

    def test_production_accepts_https_config(self, configured, monkeypatch):
        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        assert settings.digilocker_configuration_errors() == []
        assert settings.digilocker_is_configured() is True


# ── PKCE / HMAC / discovery / ID token helpers ──────────────────────────────


class TestCryptoAndTokenValidation:
    def test_pkce_s256_matches_rfc_vector(self):
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        assert pkce_code_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"

    def test_subject_hash_is_keyed_hmac_hex(self):
        digest = hash_identity_subject(RAW_SUBJECT, HMAC_KEY)
        assert len(digest) == 64
        expected = hmac.new(
            HMAC_KEY.encode(), RAW_SUBJECT.encode(), hashlib.sha256
        ).hexdigest()
        assert digest == expected
        assert RAW_SUBJECT not in digest
        assert digest != hash_identity_subject(RAW_SUBJECT, "another-key-" + "x" * 32)
        assert digest != hash_identity_subject("other-subject", HMAC_KEY)

    def test_valid_rs256_token_returns_only_subject(self, rsa_key):
        token = _sign_id_token(rsa_key)
        assert verify_id_token(token, _jwks(rsa_key), client_id=CLIENT_ID) == RAW_SUBJECT

    @pytest.mark.parametrize(
        "overrides",
        [
            {"iss": "https://evil.example"},
            {"aud": "some-other-client"},
            {"exp": int(time.time()) - 60},
            {"iat": int(time.time()) + 600},
            {"sub": ""},
        ],
    )
    def test_invalid_claim_tokens_are_rejected(self, rsa_key, overrides):
        token = _sign_id_token(rsa_key, overrides=overrides)
        with pytest.raises(DigiLockerVerificationError):
            verify_id_token(token, _jwks(rsa_key), client_id=CLIENT_ID)

    def test_wrong_key_kid_and_malformed_tokens_are_rejected(self, rsa_key, other_rsa_key):
        wrong_signature = _sign_id_token(other_rsa_key)
        with pytest.raises(DigiLockerVerificationError):
            verify_id_token(wrong_signature, _jwks(rsa_key), client_id=CLIENT_ID)

        unknown_kid = _sign_id_token(rsa_key, kid="other-kid")
        with pytest.raises(DigiLockerVerificationError):
            verify_id_token(unknown_kid, _jwks(rsa_key, kid=TEST_KID), client_id=CLIENT_ID)

        missing_kid = _sign_id_token(rsa_key, kid=None)
        with pytest.raises(DigiLockerVerificationError):
            verify_id_token(missing_kid, _jwks(rsa_key), client_id=CLIENT_ID)

        for malformed in ("", "not-a-jwt", "a.b.c", "a.b"):
            with pytest.raises(DigiLockerVerificationError):
                verify_id_token(malformed, _jwks(rsa_key), client_id=CLIENT_ID)

    def test_non_rs256_algorithms_are_rejected(self, rsa_key):
        claims = {
            "iss": DIGILOCKER_ISSUER,
            "aud": CLIENT_ID,
            "sub": RAW_SUBJECT,
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
        }
        none_token = jwt.encode(claims, key="", algorithm="none", headers={"kid": TEST_KID})
        with pytest.raises(DigiLockerVerificationError):
            verify_id_token(none_token, _jwks(rsa_key), client_id=CLIENT_ID)
        hs_token = jwt.encode(
            claims, "secret-signing-key-at-least-32-chars", algorithm="HS256", headers={"kid": TEST_KID}
        )
        with pytest.raises(DigiLockerVerificationError):
            verify_id_token(hs_token, _jwks(rsa_key), client_id=CLIENT_ID)

    def test_discovery_must_stay_on_official_endpoints(self):
        assert validate_discovery_document(dict(VALID_DISCOVERY))["issuer"] == DIGILOCKER_ISSUER
        for key, value in (
            ("issuer", "https://evil.example"),
            ("jwks_uri", "https://evil.example/jwks"),
            ("authorization_endpoint", "https://evil.example/authorize"),
            ("token_endpoint", "https://evil.example/token"),
            ("revocation_endpoint", "https://evil.example/revoke"),
        ):
            tampered = dict(VALID_DISCOVERY)
            tampered[key] = value
            with pytest.raises(DigiLockerVerificationError):
                validate_discovery_document(tampered)
        assert validate_discovery_document(
            {"issuer": DIGILOCKER_ISSUER, "jwks_uri": DIGILOCKER_JWKS_URL}
        )["jwks_uri"] == DIGILOCKER_JWKS_URL


# ── OAuth state, PKCE params and callback ─────────────────────────────────────


class TestAuthorizationFlow:
    @pytest.mark.asyncio
    async def test_connect_builds_exact_official_pkce_url_and_state(self, configured, monkeypatch):
        cache = FakeCache()
        monkeypatch.setattr(service_module, "cache_manager", cache)
        service = DigiLockerService()

        async def _no_outbound(*_args, **_kwargs):  # pragma: no cover
            raise AssertionError("connect must not make outbound HTTP calls")

        monkeypatch.setattr(service_module.httpx, "AsyncClient", _no_outbound)
        authorization_url = await service.start_authorization("user-1")
        parsed = urllib.parse.urlsplit(authorization_url)
        query = urllib.parse.parse_qs(parsed.query)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == DIGILOCKER_AUTHORIZE_URL
        assert query["client_id"] == [CLIENT_ID]
        assert query["redirect_uri"] == [REDIRECT_URI]
        assert query["response_type"] == ["code"]
        assert query["scope"] == ["openid"]
        assert query["purpose"] == ["verification"]
        assert query["service_name"] == ["Latexy"]
        assert query["code_challenge_method"] == ["S256"]
        state = query["state"][0]
        key = f"digilocker:oauth:{state}"
        assert cache.ttls[key] == STATE_TTL_SECONDS == 600
        stored = cache.store[key]
        assert stored["user_id"] == "user-1"
        assert pkce_code_challenge(stored["code_verifier"]) == query["code_challenge"][0]
        assert len(stored["code_verifier"]) >= 43

    @pytest.mark.asyncio
    async def test_disabled_connect_raises_not_configured_without_cache(self, monkeypatch):
        monkeypatch.setattr(settings, "DIGILOCKER_ENABLED", False)
        cache = MagicMock()
        cache.set = AsyncMock(side_effect=AssertionError("cache must not be touched"))
        monkeypatch.setattr(service_module, "cache_manager", cache)
        with pytest.raises(DigiLockerNotConfiguredError):
            await DigiLockerService().start_authorization("user-1")
        cache.set.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_callback_issues_ticket_only_and_never_puts_code_in_url(self, configured, monkeypatch):
        cache = FakeCache()
        await cache.set(
            "digilocker:oauth:state-1",
            {"user_id": "user-1", "code_verifier": "verifier-1"},
            ttl=STATE_TTL_SECONDS,
        )
        monkeypatch.setattr(service_module, "cache_manager", cache)
        service = DigiLockerService()

        target = await service.handle_callback(
            code="super-secret-auth-code", state="state-1", error=None
        )
        parsed = urllib.parse.urlsplit(target)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == f"{FRONTEND_URL}/verify-identity"
        query = urllib.parse.parse_qs(parsed.query)
        assert set(query) == {"ticket"}
        assert "super-secret-auth-code" not in target
        assert "verifier-1" not in target
        ticket = query["ticket"][0]
        ticket_key = f"digilocker:complete:{ticket}"
        assert cache.ttls[ticket_key] == TICKET_TTL_SECONDS == 300
        assert cache.store[ticket_key] == {
            "user_id": "user-1",
            "code": "super-secret-auth-code",
            "code_verifier": "verifier-1",
        }
        assert "digilocker:oauth:state-1" not in cache.store

    @pytest.mark.asyncio
    async def test_callback_error_paths_redirect_without_ticket(self, configured, monkeypatch):
        cache = FakeCache()
        monkeypatch.setattr(service_module, "cache_manager", cache)
        service = DigiLockerService()

        missing_state = await service.handle_callback(code="c", state="", error=None)
        assert "error=missing_state" in missing_state
        assert "ticket=" not in missing_state

        invalid_state = await service.handle_callback(code="c", state="unknown", error=None)
        assert "error=invalid_state" in invalid_state

        await cache.set(
            "digilocker:oauth:state-denied",
            {"user_id": "user-1", "code_verifier": "verifier-1"},
            ttl=STATE_TTL_SECONDS,
        )
        denied = await service.handle_callback(code=None, state="state-denied", error="access_denied")
        assert "error=access_denied" in denied
        assert "ticket=" not in denied

        await cache.set(
            "digilocker:oauth:state-nocode",
            {"user_id": "user-1", "code_verifier": "verifier-1"},
            ttl=STATE_TTL_SECONDS,
        )
        missing_code = await service.handle_callback(code=None, state="state-nocode", error=None)
        assert "error=missing_code" in missing_code
        assert "ticket=" not in missing_code

    @pytest.mark.asyncio
    async def test_disabled_callback_redirects_unavailable_without_redis(self, monkeypatch):
        monkeypatch.setattr(settings, "DIGILOCKER_ENABLED", False)
        monkeypatch.setattr(settings, "FRONTEND_URL", FRONTEND_URL)
        cache = MagicMock()
        cache.pop = AsyncMock(side_effect=AssertionError("cache must not be touched"))
        monkeypatch.setattr(service_module, "cache_manager", cache)
        target = await DigiLockerService().handle_callback(code="c", state="s", error=None)
        assert target == f"{FRONTEND_URL}/verify-identity?error=unavailable"
        cache.pop.assert_not_awaited()


# ── Completion, token verification, revocation and outages ───────────────────


class TestCompletion:
    @pytest.mark.asyncio
    async def test_complete_verifies_token_revokes_tokens_and_redacts(self, configured, monkeypatch, rsa_key, caplog):
        cache = FakeCache()
        ticket = await _seed_ticket(cache, user_id="user-1")
        monkeypatch.setattr(service_module, "cache_manager", cache)
        id_token = _sign_id_token(rsa_key)
        transport = FakeDigiLockerTransport(id_token=id_token, jwks=_jwks(rsa_key))
        service = _service_with_transport(monkeypatch, transport)

        with caplog.at_level("DEBUG"):
            result = await service.complete_verification(user_id="user-1", ticket=ticket)

        expected_hash = hash_identity_subject(RAW_SUBJECT, HMAC_KEY)
        assert result.provider == DIGILOCKER_PROVIDER == "digilocker"
        assert result.issuer == DIGILOCKER_ISSUER
        assert result.assurance_level == DIGILOCKER_ASSURANCE_LEVEL == "digilocker_oidc"
        assert result.subject_hash == expected_hash
        assert isinstance(result.verified_at, datetime)
        rendered = repr(result)
        for secret in (
            RAW_SUBJECT,
            "secret-access-token",
            "secret-refresh-token",
            id_token,
            "identity-owner@example.invalid",
            "Identity Owner",
        ):
            assert secret not in rendered

        assert transport.requests[0]["method"] == "GET"
        assert transport.requests[0]["url"] == DIGILOCKER_DISCOVERY_URL
        token_forms = transport.forms_for(DIGILOCKER_TOKEN_URL)
        assert len(token_forms) == 1
        assert token_forms[0] == {
            "grant_type": "authorization_code",
            "code": "auth-code-1",
            "redirect_uri": REDIRECT_URI,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "code_verifier": "verifier-1",
        }
        jwks_requests = [item for item in transport.requests if item["url"] == DIGILOCKER_JWKS_URL]
        assert len(jwks_requests) == 1
        revoke_forms = transport.forms_for(REVOCATION_URL)
        assert [form["token"] for form in revoke_forms] == [
            "secret-access-token",
            "secret-refresh-token",
        ]
        assert {form["token_type_hint"] for form in revoke_forms} == {
            "access_token",
            "refresh_token",
        }
        assert all("secret-access-token" not in item["url"] for item in transport.requests)
        assert all("secret-refresh-token" not in item["url"] for item in transport.requests)

        log_text = "\n".join(record.getMessage() for record in caplog.records)
        for secret in (
            RAW_SUBJECT,
            "secret-access-token",
            "secret-refresh-token",
            "auth-code-1",
            "verifier-1",
            CLIENT_SECRET,
            HMAC_KEY,
            id_token,
        ):
            assert secret not in log_text

    @pytest.mark.asyncio
    async def test_revocation_failure_is_best_effort(self, configured, monkeypatch, rsa_key):
        cache = FakeCache()
        ticket = await _seed_ticket(cache, user_id="user-1")
        monkeypatch.setattr(service_module, "cache_manager", cache)
        transport = FakeDigiLockerTransport(
            id_token=_sign_id_token(rsa_key),
            jwks=_jwks(rsa_key),
            statuses={"revoke": 500},
        )
        service = _service_with_transport(monkeypatch, transport)
        result = await service.complete_verification(user_id="user-1", ticket=ticket)
        assert result.subject_hash == hash_identity_subject(RAW_SUBJECT, HMAC_KEY)
        assert len(transport.forms_for(REVOCATION_URL)) == 2

        cache2 = FakeCache()
        ticket2 = await _seed_ticket(cache2, user_id="user-1")
        monkeypatch.setattr(service_module, "cache_manager", cache2)
        transport2 = FakeDigiLockerTransport(
            id_token=_sign_id_token(rsa_key),
            jwks=_jwks(rsa_key),
            raise_on="revoke",
        )
        service2 = _service_with_transport(monkeypatch, transport2)
        result2 = await service2.complete_verification(user_id="user-1", ticket=ticket2)
        assert result2.subject_hash == hash_identity_subject(RAW_SUBJECT, HMAC_KEY)

    @pytest.mark.asyncio
    async def test_cross_user_ticket_rejection_preserves_owner_ticket(self, configured, monkeypatch, rsa_key):
        cache = FakeCache()
        ticket = await _seed_ticket(cache, user_id="owner-user")
        monkeypatch.setattr(service_module, "cache_manager", cache)
        transport = FakeDigiLockerTransport(
            id_token=_sign_id_token(rsa_key), jwks=_jwks(rsa_key)
        )
        service = _service_with_transport(monkeypatch, transport)

        with pytest.raises(DigiLockerTicketOwnerError):
            await service.complete_verification(user_id="intruder-user", ticket=ticket)
        assert cache.pop_calls == []
        assert f"digilocker:complete:{ticket}" in cache.store
        assert transport.requests == []

        result = await service.complete_verification(user_id="owner-user", ticket=ticket)
        assert result.subject_hash == hash_identity_subject(RAW_SUBJECT, HMAC_KEY)

    @pytest.mark.asyncio
    async def test_atomic_pop_ownership_recheck_rejects_race(self, configured, monkeypatch):
        pending = {
            "user_id": "owner-user",
            "code": "auth-code-1",
            "code_verifier": "verifier-1",
        }
        cache = PeekPopCache(pending)
        await cache.set("digilocker:complete:ticket-1", pending, ttl=TICKET_TTL_SECONDS)
        # Make pop return a different owner to simulate a racing/replaced value.
        cache.pop_value = {**pending, "user_id": "other-user"}
        monkeypatch.setattr(service_module, "cache_manager", cache)
        service = DigiLockerService()
        with pytest.raises(DigiLockerTicketOwnerError):
            await service.complete_verification(user_id="owner-user", ticket="ticket-1")
        assert cache.pop_calls == ["digilocker:complete:ticket-1"]

    @pytest.mark.asyncio
    async def test_replayed_and_expired_tickets_are_rejected(self, configured, monkeypatch, rsa_key):
        cache = FakeCache()
        ticket = await _seed_ticket(cache, user_id="user-1")
        monkeypatch.setattr(service_module, "cache_manager", cache)
        transport = FakeDigiLockerTransport(
            id_token=_sign_id_token(rsa_key), jwks=_jwks(rsa_key)
        )
        service = _service_with_transport(monkeypatch, transport)

        await service.complete_verification(user_id="user-1", ticket=ticket)
        with pytest.raises(DigiLockerTicketError):
            await service.complete_verification(user_id="user-1", ticket=ticket)
        assert len(transport.forms_for(DIGILOCKER_TOKEN_URL)) == 1

        with pytest.raises(DigiLockerTicketError):
            await service.complete_verification(user_id="user-1", ticket="missing-ticket")

    @pytest.mark.asyncio
    async def test_disabled_complete_fails_closed_before_ticket_lookup(self, monkeypatch):
        monkeypatch.setattr(settings, "DIGILOCKER_ENABLED", False)
        cache = MagicMock()
        cache.get = AsyncMock(side_effect=AssertionError("cache must not be touched"))
        monkeypatch.setattr(service_module, "cache_manager", cache)
        with pytest.raises(DigiLockerNotConfiguredError):
            await DigiLockerService().complete_verification(user_id="user-1", ticket="ticket-1")
        cache.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_wrong_issuer_audience_key_or_expired_token_rejects_and_revokes(
        self, configured, monkeypatch, rsa_key, other_rsa_key
    ):
        cases = [
            {"overrides": {"iss": "https://evil.example"}},
            {"overrides": {"aud": "wrong-client"}},
            {"overrides": {"exp": int(time.time()) - 120}},
        ]
        for index, case in enumerate(cases):
            cache = FakeCache()
            ticket = f"ticket-{index}"
            await cache.set(
                f"digilocker:complete:{ticket}",
                {"user_id": "user-1", "code": "code", "code_verifier": "verifier"},
                ttl=TICKET_TTL_SECONDS,
            )
            monkeypatch.setattr(service_module, "cache_manager", cache)
            transport = FakeDigiLockerTransport(
                id_token=_sign_id_token(rsa_key, **case),
                jwks=_jwks(rsa_key),
            )
            service = _service_with_transport(monkeypatch, transport)
            with pytest.raises(DigiLockerVerificationError):
                await service.complete_verification(user_id="user-1", ticket=ticket)
            assert len(transport.forms_for(REVOCATION_URL)) == 2

        cache = FakeCache()
        ticket = await _seed_ticket(cache, user_id="user-1")
        monkeypatch.setattr(service_module, "cache_manager", cache)
        transport = FakeDigiLockerTransport(
            id_token=_sign_id_token(other_rsa_key),
            jwks=_jwks(rsa_key),
        )
        service = _service_with_transport(monkeypatch, transport)
        with pytest.raises(DigiLockerVerificationError):
            await service.complete_verification(user_id="user-1", ticket=ticket)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure_point", ["discovery", "token", "jwks"])
    async def test_provider_outages_fail_as_unavailable(self, configured, monkeypatch, rsa_key, failure_point):
        cache = FakeCache()
        ticket = await _seed_ticket(cache, user_id="user-1")
        monkeypatch.setattr(service_module, "cache_manager", cache)
        transport = FakeDigiLockerTransport(
            id_token=_sign_id_token(rsa_key),
            jwks=_jwks(rsa_key),
            raise_on=failure_point,
        )
        service = _service_with_transport(monkeypatch, transport)
        with pytest.raises(DigiLockerUnavailableError):
            await service.complete_verification(user_id="user-1", ticket=ticket)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure_point", ["discovery", "token", "jwks"])
    async def test_provider_5xx_fails_as_unavailable(self, configured, monkeypatch, rsa_key, failure_point):
        cache = FakeCache()
        ticket = await _seed_ticket(cache, user_id="user-1")
        monkeypatch.setattr(service_module, "cache_manager", cache)
        transport = FakeDigiLockerTransport(
            id_token=_sign_id_token(rsa_key),
            jwks=_jwks(rsa_key),
            statuses={failure_point: 503},
        )
        service = _service_with_transport(monkeypatch, transport)
        with pytest.raises(DigiLockerUnavailableError):
            await service.complete_verification(user_id="user-1", ticket=ticket)

    @pytest.mark.asyncio
    async def test_token_endpoint_rejection_fails_verification(self, configured, monkeypatch):
        cache = FakeCache()
        ticket = await _seed_ticket(cache, user_id="user-1")
        monkeypatch.setattr(service_module, "cache_manager", cache)
        transport = FakeDigiLockerTransport(statuses={"token": 400})
        service = _service_with_transport(monkeypatch, transport)
        with pytest.raises(DigiLockerVerificationError):
            await service.complete_verification(user_id="user-1", ticket=ticket)

    @pytest.mark.asyncio
    async def test_invalid_discovery_is_rejected_before_token_exchange(self, configured, monkeypatch):
        cache = FakeCache()
        ticket = await _seed_ticket(cache, user_id="user-1")
        monkeypatch.setattr(service_module, "cache_manager", cache)
        bad_discovery = dict(VALID_DISCOVERY, jwks_uri="https://evil.example/jwks")
        transport = FakeDigiLockerTransport(discovery=bad_discovery)
        service = _service_with_transport(monkeypatch, transport)
        with pytest.raises(DigiLockerVerificationError):
            await service.complete_verification(user_id="user-1", ticket=ticket)
        assert transport.forms_for(DIGILOCKER_TOKEN_URL) == []

    @pytest.mark.parametrize("environment", ["production", "staging", "development"])
    def test_fake_transport_injection_is_rejected_outside_tests(self, monkeypatch, environment):
        monkeypatch.setattr(settings, "ENVIRONMENT", environment)
        with pytest.raises(RuntimeError, match="only allowed in tests"):
            DigiLockerService(transport=httpx.MockTransport(lambda request: httpx.Response(500)))


# ── Route integration tests (DB-backed) ─────────────────────────────────────


def _load_migration():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0128_identity_verifications.py"
    spec = importlib.util.spec_from_file_location("latexy_digilocker_migration", path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


class TestMigrationAndModel:
    def test_migration_is_additive_reversible_and_chains_to_0124(self):
        migration = _load_migration()
        assert migration.revision == "0128_identity_verifications"
        assert migration.down_revision == "0124_campaign_cost_reporting"

        created: list[str] = []
        dropped: list[str] = []

        class FakeOp:
            def create_table(self, name, *args, **kwargs):
                created.append(name)
                table = Table(name, MetaData(), *args)
                self.columns = {column.name: column for column in table.columns}
                self.constraints = {c.name: c for c in table.constraints}

            def drop_table(self, name):
                dropped.append(name)

        migration.op = FakeOp()
        migration.upgrade()
        assert created == ["identity_verifications"]
        columns = migration.op.columns
        assert set(columns) == {
            "user_id",
            "provider",
            "issuer",
            "subject_hash",
            "assurance_level",
            "verified_at",
            "created_at",
            "updated_at",
        }
        assert columns["user_id"].primary_key is True
        fks = list(columns["user_id"].foreign_keys)
        assert len(fks) == 1
        assert fks[0].target_fullname == "users.id"
        assert fks[0].ondelete == "CASCADE"
        assert columns["provider"].type.length == 32
        assert columns["issuer"].type.length == 255
        assert columns["subject_hash"].type.length == 64
        assert columns["assurance_level"].server_default.arg == "digilocker_oidc"
        assert columns["verified_at"].type.timezone is True
        unique = migration.op.constraints["uq_identity_verifications_subject"]
        assert [column.name for column in unique.columns] == [
            "provider",
            "issuer",
            "subject_hash",
        ]
        migration.downgrade()
        assert dropped == ["identity_verifications"]

    def test_model_matches_migration_metadata_and_stores_no_subject(self):
        table = IdentityVerification.__table__
        assert table.name == "identity_verifications"
        assert set(table.c.keys()) == {
            "user_id",
            "provider",
            "issuer",
            "subject_hash",
            "assurance_level",
            "verified_at",
            "created_at",
            "updated_at",
        }
        assert table.c.user_id.primary_key is True
        assert table.c.user_id.foreign_keys
        fk = next(iter(table.c.user_id.foreign_keys))
        assert fk.target_fullname == "users.id"
        assert fk.ondelete == "CASCADE"
        assert table.c.subject_hash.type.length == 64
        unique = next(
            constraint for constraint in table.constraints
            if constraint.name == "uq_identity_verifications_subject"
        )
        assert [column.name for column in unique.columns] == [
            "provider",
            "issuer",
            "subject_hash",
        ]
        column_names = set(table.c.keys())
        assert "subject" not in column_names
        assert "id_token" not in column_names
        assert "access_token" not in column_names
        assert "refresh_token" not in column_names


class TestGdprHandling:
    def test_deletion_step_and_export_scope_cover_identity_verifications(self):
        steps = {step.key: step for step in gdpr_service.DELETION_STEPS}
        step = steps["identity_verifications"]
        assert step.table == "identity_verifications"
        assert step.action == "delete"
        assert "DELETE FROM identity_verifications WHERE user_id" in step.sql
        ordered_tables = [item.table for item in gdpr_service.DELETION_STEPS]
        assert ordered_tables.index("identity_verifications") < ordered_tables.index("users")
        scope = gdpr_service.public_policy()["export_scope"]
        assert "identity_verification_metadata" in scope["included"]
        assert any("DigiLocker" in item for item in scope["excluded"])


async def _user_id_for_headers(db: AsyncSession, headers: dict) -> str:
    token = headers["Authorization"].removeprefix("Bearer ")
    result = await db.execute(
        text('SELECT "userId" FROM session WHERE token = :token'), {"token": token}
    )
    return str(result.scalar_one())


@pytest.fixture()
async def clean_identity_rows(db_session):
    await db_session.execute(delete(IdentityVerification))
    await db_session.commit()
    yield
    await db_session.execute(delete(IdentityVerification))
    await db_session.commit()


@pytest.fixture()
def route_service(monkeypatch, configured, rsa_key):
    from app.api import digilocker_routes

    cache = FakeCache()
    monkeypatch.setattr(service_module, "cache_manager", cache)
    transport = FakeDigiLockerTransport(
        id_token=_sign_id_token(rsa_key),
        jwks=_jwks(rsa_key),
    )
    service = DigiLockerService(transport=transport.transport())
    monkeypatch.setattr(digilocker_routes, "digilocker_service", service)
    return service, cache, transport


class TestRoutes:
    @pytest.mark.asyncio
    async def test_disabled_endpoints_fail_closed_without_outbound_calls(
        self, client, auth_headers, configured, monkeypatch
    ):
        monkeypatch.setattr(settings, "DIGILOCKER_ENABLED", False)
        cache = MagicMock()
        cache.set = AsyncMock(side_effect=AssertionError("cache must not be touched"))
        cache.get = AsyncMock(side_effect=AssertionError("cache must not be touched"))
        cache.pop = AsyncMock(side_effect=AssertionError("cache must not be touched"))
        monkeypatch.setattr(service_module, "cache_manager", cache)
        monkeypatch.setattr(
            service_module.httpx,
            "AsyncClient",
            MagicMock(side_effect=AssertionError("no outbound HTTP when disabled")),
        )

        status = await client.get("/identity/digilocker/status", headers=auth_headers)
        assert status.status_code == 200
        assert status.json() == {
            "enabled": False,
            "verified": False,
            "verified_at": None,
            "assurance_level": None,
        }
        connect = await client.post("/identity/digilocker/connect", headers=auth_headers)
        assert connect.status_code == 503
        complete = await client.post(
            "/identity/digilocker/complete",
            headers=auth_headers,
            json={"ticket": "ticket-1"},
        )
        assert complete.status_code == 503
        callback = await client.get(
            "/identity/digilocker/callback?code=code&state=state",
            follow_redirects=False,
        )
        assert callback.status_code == 302
        assert callback.headers["location"] == f"{FRONTEND_URL}/verify-identity?error=unavailable"
        assert "code=" not in callback.headers["location"]
        cache.set.assert_not_awaited()
        cache.get.assert_not_awaited()
        cache.pop.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_authenticated_endpoints_require_auth(self, client, monkeypatch):
        monkeypatch.setattr(settings, "DIGILOCKER_ENABLED", False)
        assert (await client.get("/identity/digilocker/status")).status_code == 401
        assert (await client.post("/identity/digilocker/connect")).status_code == 401
        assert (
            await client.post("/identity/digilocker/complete", json={"ticket": "t"})
        ).status_code == 401
        assert (await client.delete("/identity/digilocker")).status_code == 401

    @pytest.mark.asyncio
    async def test_full_flow_stores_only_hmac_metadata_and_unlink_is_idempotent(
        self, client, auth_headers, db_session, route_service, configured, clean_identity_rows
    ):
        service, cache, transport = route_service
        user_id = await _user_id_for_headers(db_session, auth_headers)

        unverified = await client.get("/identity/digilocker/status", headers=auth_headers)
        assert unverified.status_code == 200
        assert unverified.json()["enabled"] is True
        assert unverified.json()["verified"] is False

        connect = await client.post("/identity/digilocker/connect", headers=auth_headers)
        assert connect.status_code == 200
        authorization_url = connect.json()["authorization_url"]
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(authorization_url).query)
        state = query["state"][0]
        assert f"digilocker:oauth:{state}" in cache.store

        callback = await client.get(
            f"/identity/digilocker/callback?code=auth-code-1&state={state}",
            follow_redirects=False,
        )
        assert callback.status_code == 302
        location = callback.headers["location"]
        assert location.startswith(f"{FRONTEND_URL}/verify-identity?ticket=")
        assert "auth-code-1" not in location
        assert "verifier" not in location
        ticket = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["ticket"][0]

        complete = await client.post(
            "/identity/digilocker/complete",
            headers=auth_headers,
            json={"ticket": ticket},
        )
        assert complete.status_code == 200, complete.text
        body = complete.json()
        assert body["success"] is True and body["verified"] is True
        assert body["provider"] == "digilocker"
        assert body["assurance_level"] == "digilocker_oidc"
        for forbidden in (
            RAW_SUBJECT,
            "secret-access-token",
            "secret-refresh-token",
            "identity-owner@example.invalid",
            "auth-code-1",
        ):
            assert forbidden not in complete.text

        rows = (
            await db_session.execute(
                select(IdentityVerification).where(IdentityVerification.user_id == user_id)
            )
        ).scalars().all()
        assert len(rows) == 1
        row = rows[0]
        assert row.provider == "digilocker"
        assert row.issuer == DIGILOCKER_ISSUER
        assert row.subject_hash == hash_identity_subject(RAW_SUBJECT, HMAC_KEY)
        assert row.assurance_level == "digilocker_oidc"
        assert row.verified_at is not None
        stored_values = {
            str(value)
            for column in IdentityVerification.__table__.columns
            for value in (getattr(row, column.name),)
        }
        assert RAW_SUBJECT not in stored_values
        assert "secret-access-token" not in stored_values
        assert "secret-refresh-token" not in stored_values

        status = await client.get("/identity/digilocker/status", headers=auth_headers)
        assert status.status_code == 200
        assert status.json()["verified"] is True
        assert status.json()["verified_at"] is not None

        unlink = await client.delete("/identity/digilocker", headers=auth_headers)
        assert unlink.status_code == 200
        assert unlink.json()["success"] is True
        unlink_again = await client.delete("/identity/digilocker", headers=auth_headers)
        assert unlink_again.status_code == 200
        remaining = (
            await db_session.execute(
                select(IdentityVerification).where(IdentityVerification.user_id == user_id)
            )
        ).scalars().all()
        assert remaining == []
        post_unlink = await client.get("/identity/digilocker/status", headers=auth_headers)
        assert post_unlink.json()["verified"] is False
        assert transport.requests

    @pytest.mark.asyncio
    async def test_cross_user_ticket_rejected_then_owner_can_complete(
        self, client, auth_headers, auth_headers2, db_session, route_service, configured,
        clean_identity_rows,
    ):
        service, cache, transport = route_service
        connect = await client.post("/identity/digilocker/connect", headers=auth_headers)
        state = urllib.parse.parse_qs(
            urllib.parse.urlsplit(connect.json()["authorization_url"]).query
        )["state"][0]
        callback = await client.get(
            f"/identity/digilocker/callback?code=auth-code-1&state={state}",
            follow_redirects=False,
        )
        ticket = urllib.parse.parse_qs(
            urllib.parse.urlsplit(callback.headers["location"]).query
        )["ticket"][0]

        intruder = await client.post(
            "/identity/digilocker/complete",
            headers=auth_headers2,
            json={"ticket": ticket},
        )
        assert intruder.status_code == 403
        assert "DigiLocker verification belongs to a different user" in intruder.text
        assert transport.forms_for(DIGILOCKER_TOKEN_URL) == []

        owner = await client.post(
            "/identity/digilocker/complete",
            headers=auth_headers,
            json={"ticket": ticket},
        )
        assert owner.status_code == 200

        replay = await client.post(
            "/identity/digilocker/complete",
            headers=auth_headers,
            json={"ticket": ticket},
        )
        assert replay.status_code == 400
        assert "invalid or expired" in replay.text

    @pytest.mark.asyncio
    async def test_duplicate_subject_returns_generic_409_without_leaking_identifiers(
        self, client, auth_headers, auth_headers2, db_session, route_service, configured,
        clean_identity_rows,
    ):
        service, cache, transport = route_service
        for headers in (auth_headers, auth_headers2):
            connect = await client.post("/identity/digilocker/connect", headers=headers)
            state = urllib.parse.parse_qs(
                urllib.parse.urlsplit(connect.json()["authorization_url"]).query
            )["state"][0]
            callback = await client.get(
                f"/identity/digilocker/callback?code=auth-code-1&state={state}",
                follow_redirects=False,
            )
            ticket = urllib.parse.parse_qs(
                urllib.parse.urlsplit(callback.headers["location"]).query
            )["ticket"][0]
            response = await client.post(
                "/identity/digilocker/complete",
                headers=headers,
                json={"ticket": ticket},
            )
            if headers is auth_headers:
                assert response.status_code == 200
            else:
                assert response.status_code == 409
                expected_hash = hash_identity_subject(RAW_SUBJECT, HMAC_KEY)
                for forbidden in (
                    RAW_SUBJECT,
                    expected_hash,
                    "identity-owner@example.invalid",
                    "secret-access-token",
                ):
                    assert forbidden not in response.text

    @pytest.mark.asyncio
    async def test_complete_outage_returns_503_and_invalid_ticket_returns_400(
        self, client, auth_headers, db_session, route_service, configured, monkeypatch,
        clean_identity_rows,
    ):
        service, cache, transport = route_service
        transport.raise_on = "discovery"
        connect = await client.post("/identity/digilocker/connect", headers=auth_headers)
        state = urllib.parse.parse_qs(
            urllib.parse.urlsplit(connect.json()["authorization_url"]).query
        )["state"][0]
        callback = await client.get(
            f"/identity/digilocker/callback?code=auth-code-1&state={state}",
            follow_redirects=False,
        )
        ticket = urllib.parse.parse_qs(
            urllib.parse.urlsplit(callback.headers["location"]).query
        )["ticket"][0]
        outage = await client.post(
            "/identity/digilocker/complete",
            headers=auth_headers,
            json={"ticket": ticket},
        )
        assert outage.status_code == 503
        assert "temporarily unavailable" in outage.text

        bad_ticket = await client.post(
            "/identity/digilocker/complete",
            headers=auth_headers,
            json={"ticket": "not-a-real-ticket"},
        )
        assert bad_ticket.status_code == 400
        assert "invalid or expired" in bad_ticket.text

    @pytest.mark.asyncio
    async def test_route_rate_limit_bucket_registration(self):
        from app.middleware import rate_limiting
        from app.services import rate_limit_metrics_service

        assert "/identity/digilocker/connect" in rate_limiting._INTEGRATION_PATHS
        assert "/identity/digilocker/connect" in rate_limit_metrics_service._INTEGRATION_ROUTE_PATHS
