"""DigiLocker India identity verification pilot service (#1343).

Privacy-preserving OAuth2/OIDC (authorization code + PKCE S256) client for the
official DigiLocker issuer. The service keeps OAuth state and the one-time
completion ticket in Redis, verifies the RS256 ID token against the pinned
official discovery/JWKS endpoints, and returns only keyed subject metadata.
Raw provider subjects, ID tokens and access/refresh tokens are never persisted,
returned to callers, or logged.

The official issuer/endpoints are constants and cannot be redirected by
configuration or an API response. A fake HTTP transport may be injected by
tests only; production-like environments reject any injection.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
import jwt

from ..core.config import DIGILOCKER_OFFICIAL_ISSUER, settings
from ..core.logging import get_logger
from ..core.redis import cache_manager

logger = get_logger(__name__)

DIGILOCKER_PROVIDER = "digilocker"
DIGILOCKER_ISSUER = DIGILOCKER_OFFICIAL_ISSUER
DIGILOCKER_HOST = "digilocker.meripehchaan.gov.in"
DIGILOCKER_AUTHORIZE_URL = f"{DIGILOCKER_ISSUER}/public/oauth2/1/authorize"
DIGILOCKER_TOKEN_URL = f"{DIGILOCKER_ISSUER}/public/oauth2/2/token"
DIGILOCKER_JWKS_URL = f"{DIGILOCKER_ISSUER}/public/oauth2/jwks"
DIGILOCKER_DISCOVERY_URL = f"{DIGILOCKER_ISSUER}/.well-known/openid-configuration"
DIGILOCKER_SCOPE = "openid"
DIGILOCKER_PURPOSE = "verification"
DIGILOCKER_SERVICE_NAME = "Latexy"
DIGILOCKER_ASSURANCE_LEVEL = "digilocker_oidc"

STATE_TTL_SECONDS = 600
TICKET_TTL_SECONDS = 300
_STATE_KEY_PREFIX = "digilocker:oauth:"
_TICKET_KEY_PREFIX = "digilocker:complete:"
_MAX_RESPONSE_BYTES = 512 * 1024
_HTTP_TIMEOUT_SECONDS = 10.0


class DigiLockerError(Exception):
    """Base error with a fixed, non-sensitive code suitable for routing."""

    def __init__(self, code: str = "digilocker_error"):
        super().__init__(code)
        self.code = code


class DigiLockerNotConfiguredError(DigiLockerError):
    pass


class DigiLockerUnavailableError(DigiLockerError):
    pass


class DigiLockerTicketError(DigiLockerError):
    pass


class DigiLockerTicketOwnerError(DigiLockerTicketError):
    pass


class DigiLockerVerificationError(DigiLockerError):
    pass


@dataclass(frozen=True)
class DigiLockerVerificationResult:
    """Only non-sensitive verification metadata returned by the provider step."""

    provider: str
    issuer: str
    subject_hash: str
    assurance_level: str
    verified_at: datetime


def pkce_code_challenge(code_verifier: str) -> str:
    """Return the RFC 7636 S256 challenge for ``code_verifier``."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def hash_identity_subject(subject: str, key: str) -> str:
    """Return a keyed HMAC-SHA256 hex digest for the provider subject."""
    if not subject or not key:
        raise ValueError("subject and HMAC key are required")
    return hmac.new(key.encode("utf-8"), subject.encode("utf-8"), hashlib.sha256).hexdigest()


def _is_official_https_url(value: str) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and (parsed.hostname or "").lower() == DIGILOCKER_HOST
        and parsed.port is None
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
    )


def validate_discovery_document(document: Any) -> dict[str, Any]:
    """Validate the official discovery document and pinned endpoints.

    Only the official issuer/JWKS (and, when advertised, the official
    authorize/token/revocation endpoints) are accepted. Any other host or path
    fails closed so a compromised discovery response cannot redirect exchange
    or key material.
    """
    if not isinstance(document, dict):
        raise DigiLockerVerificationError("discovery_invalid")
    issuer = document.get("issuer")
    if not isinstance(issuer, str) or issuer.strip().rstrip("/") != DIGILOCKER_ISSUER:
        raise DigiLockerVerificationError("discovery_issuer_mismatch")
    if document.get("jwks_uri") != DIGILOCKER_JWKS_URL:
        raise DigiLockerVerificationError("discovery_jwks_mismatch")
    for key, expected in (
        ("authorization_endpoint", DIGILOCKER_AUTHORIZE_URL),
        ("token_endpoint", DIGILOCKER_TOKEN_URL),
    ):
        value = document.get(key)
        if value is not None and value != expected:
            raise DigiLockerVerificationError(f"discovery_{key}_mismatch")
    revocation = document.get("revocation_endpoint")
    if revocation is not None and not _is_official_https_url(revocation):
        raise DigiLockerVerificationError("discovery_revocation_mismatch")
    return document


def verify_id_token(
    id_token: str,
    jwks: Any,
    *,
    client_id: str,
    issuer: str = DIGILOCKER_ISSUER,
) -> str:
    """Verify an RS256 ID token using the JWKS and return only its ``sub``.

    The header ``alg`` must be RS256 and ``kid`` must resolve to an RSA signing
    key in the JWKS. Only the standard identity claims ``iss``, ``aud``,
    ``exp``, ``iat`` and ``sub`` are required and consumed; all other claims
    are ignored and never returned.
    """
    if not isinstance(id_token, str) or not id_token or len(id_token) > 16384:
        raise DigiLockerVerificationError("id_token_malformed")
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.InvalidTokenError:
        raise DigiLockerVerificationError("id_token_malformed") from None
    if not isinstance(header, dict) or header.get("alg") != "RS256":
        raise DigiLockerVerificationError("id_token_algorithm")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid or len(kid) > 256:
        raise DigiLockerVerificationError("id_token_kid")
    if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
        raise DigiLockerVerificationError("jwks_invalid")

    matching_key: Optional[dict[str, Any]] = None
    for candidate in jwks["keys"]:
        if not isinstance(candidate, dict):
            continue
        if candidate.get("kid") != kid:
            continue
        if candidate.get("kty") != "RSA":
            continue
        if candidate.get("use") not in (None, "sig"):
            continue
        if candidate.get("alg") not in (None, "RS256"):
            continue
        matching_key = candidate
        break
    if matching_key is None:
        raise DigiLockerVerificationError("id_token_key_not_found")
    try:
        public_key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(matching_key))
    except Exception:  # noqa: BLE001 - malformed JWK must fail closed
        raise DigiLockerVerificationError("jwks_invalid") from None

    try:
        claims = jwt.decode(
            id_token,
            public_key,
            algorithms=["RS256"],
            audience=client_id,
            issuer=issuer,
            options={
                "require": ["exp", "iat", "sub", "iss", "aud"],
                "verify_signature": True,
                "verify_exp": True,
                "verify_iat": True,
                "verify_iss": True,
                "verify_aud": True,
            },
        )
    except jwt.ExpiredSignatureError:
        raise DigiLockerVerificationError("id_token_expired") from None
    except jwt.InvalidTokenError:
        raise DigiLockerVerificationError("id_token_invalid") from None

    subject = claims.get("sub")
    if (
        not isinstance(subject, str)
        or not subject.strip()
        or len(subject) > 512
        or "\x00" in subject
    ):
        raise DigiLockerVerificationError("id_token_subject")
    return subject


class DigiLockerService:
    """Async DigiLocker OIDC client with pinned endpoints.

    ``transport`` exists solely so tests can inject a fake provider. It is
    rejected in production-like environments and is never configurable via
    environment variables.
    """

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None):
        if transport is not None and not self._test_environment():
            raise RuntimeError("DigiLocker fake transport injection is only allowed in tests")
        self._transport = transport

    @staticmethod
    def _test_environment() -> bool:
        return settings.normalized_environment in {"test", "testing"}

    # ── configuration helpers ────────────────────────────────────────────────

    @staticmethod
    def _client_id() -> str:
        return (settings.DIGILOCKER_CLIENT_ID or "").strip()

    @staticmethod
    def _client_secret() -> str:
        return (settings.DIGILOCKER_CLIENT_SECRET or "").strip()

    @staticmethod
    def _redirect_uri() -> str:
        return (settings.DIGILOCKER_REDIRECT_URI or "").strip()

    @staticmethod
    def _hmac_key() -> str:
        return (settings.DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY or "").strip()

    @staticmethod
    def _require_enabled() -> None:
        if not settings.digilocker_is_configured():
            raise DigiLockerNotConfiguredError("not_configured")

    def _assert_transport_allowed(self) -> None:
        if self._transport is not None and not self._test_environment():
            raise RuntimeError("DigiLocker fake transport injection is only allowed in tests")

    # ── authorization flow ───────────────────────────────────────────────────

    async def start_authorization(self, user_id: str) -> str:
        """Create OAuth state + PKCE verifier and return the authorize URL."""
        self._require_enabled()
        state = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64)
        code_challenge = pkce_code_challenge(code_verifier)
        try:
            await cache_manager.set(
                f"{_STATE_KEY_PREFIX}{state}",
                {"user_id": str(user_id), "code_verifier": code_verifier},
                ttl=STATE_TTL_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - Redis outage must fail closed
            logger.warning("DigiLocker state storage failed (%s)", type(exc).__name__)
            raise DigiLockerUnavailableError("state_store") from None

        params = {
            "client_id": self._client_id(),
            "redirect_uri": self._redirect_uri(),
            "response_type": "code",
            "scope": DIGILOCKER_SCOPE,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "purpose": DIGILOCKER_PURPOSE,
            "service_name": DIGILOCKER_SERVICE_NAME,
        }
        return f"{DIGILOCKER_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"

    def _frontend_redirect(
        self,
        *,
        ticket: str | None = None,
        error: str | None = None,
    ) -> str:
        base = (settings.FRONTEND_URL or "").strip().rstrip("/")
        query: dict[str, str] = {}
        if ticket is not None:
            query["ticket"] = ticket
        if error is not None:
            query["error"] = error
        return f"{base}/verify-identity?{urllib.parse.urlencode(query)}"

    def error_redirect(self, reason: str) -> str:
        """Return the safe frontend error redirect for a callback failure."""
        return self._frontend_redirect(error=reason)

    async def handle_callback(
        self,
        *,
        code: str | None,
        state: str | None,
        error: str | None,
    ) -> str:
        """Consume OAuth state and return a frontend redirect with a ticket only."""
        if not settings.digilocker_is_configured():
            return self.error_redirect("unavailable")
        if not state:
            return self.error_redirect("missing_state")
        try:
            oauth_state = await cache_manager.pop(f"{_STATE_KEY_PREFIX}{state}")
        except Exception as exc:  # noqa: BLE001 - Redis outage must not leak state
            logger.warning("DigiLocker state lookup failed (%s)", type(exc).__name__)
            return self.error_redirect("unavailable")
        if (
            not isinstance(oauth_state, dict)
            or not oauth_state.get("user_id")
            or not oauth_state.get("code_verifier")
        ):
            return self.error_redirect("invalid_state")
        if error:
            reason = "access_denied" if error == "access_denied" else "provider_error"
            return self.error_redirect(reason)
        if not code:
            return self.error_redirect("missing_code")

        ticket = secrets.token_urlsafe(32)
        try:
            await cache_manager.set(
                f"{_TICKET_KEY_PREFIX}{ticket}",
                {
                    "user_id": str(oauth_state["user_id"]),
                    "code": code,
                    "code_verifier": str(oauth_state["code_verifier"]),
                },
                ttl=TICKET_TTL_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - fail closed if ticket cannot be stored
            logger.warning("DigiLocker ticket storage failed (%s)", type(exc).__name__)
            return self.error_redirect("unavailable")
        return self._frontend_redirect(ticket=ticket)

    # ── completion ───────────────────────────────────────────────────────────

    async def complete_verification(
        self,
        *,
        user_id: str,
        ticket: str,
    ) -> DigiLockerVerificationResult:
        """Redeem a one-time ticket owned by ``user_id`` and verify the ID token."""
        self._require_enabled()
        cleaned_ticket = (ticket or "").strip()
        if not cleaned_ticket or len(cleaned_ticket) > 256:
            raise DigiLockerTicketError("ticket_invalid")
        ticket_key = f"{_TICKET_KEY_PREFIX}{cleaned_ticket}"
        try:
            pending = await cache_manager.get(ticket_key)
        except Exception as exc:  # noqa: BLE001 - Redis outage must fail closed
            logger.warning("DigiLocker ticket lookup failed (%s)", type(exc).__name__)
            raise DigiLockerUnavailableError("ticket_store") from None
        if not isinstance(pending, dict) or not pending.get("user_id"):
            raise DigiLockerTicketError("ticket_invalid")
        intended_user_id = str(pending.get("user_id") or "")
        if not intended_user_id or not secrets.compare_digest(intended_user_id, str(user_id)):
            # Peek before consuming so a leaked ticket presented by another
            # account is rejected without destroying the rightful owner's
            # one-time completion.
            logger.warning("Rejected cross-user DigiLocker completion")
            raise DigiLockerTicketOwnerError("ticket_owner_mismatch")

        try:
            completion = await cache_manager.pop(ticket_key)
        except Exception as exc:  # noqa: BLE001 - Redis outage must fail closed
            logger.warning("DigiLocker ticket consume failed (%s)", type(exc).__name__)
            raise DigiLockerUnavailableError("ticket_store") from None
        if not isinstance(completion, dict):
            raise DigiLockerTicketError("ticket_invalid")
        intended_user_id = str(completion.get("user_id") or "")
        code = str(completion.get("code") or "")
        code_verifier = str(completion.get("code_verifier") or "")
        if not intended_user_id or not code or not code_verifier:
            raise DigiLockerTicketError("ticket_invalid")
        if not secrets.compare_digest(intended_user_id, str(user_id)):
            # Recheck after the atomic pop to close a concurrent racing request.
            logger.warning("Rejected cross-user DigiLocker completion")
            raise DigiLockerTicketOwnerError("ticket_owner_mismatch")

        return await self._exchange_and_verify(code=code, code_verifier=code_verifier)

    async def _exchange_and_verify(
        self,
        *,
        code: str,
        code_verifier: str,
    ) -> DigiLockerVerificationResult:
        discovery: Optional[dict[str, Any]] = None
        access_token: Optional[str] = None
        refresh_token: Optional[str] = None
        try:
            discovery = await self._fetch_discovery()
            token_payload = await self._exchange_code(code=code, code_verifier=code_verifier)
            raw_access = token_payload.get("access_token")
            if not isinstance(raw_access, str) or not raw_access:
                raise DigiLockerVerificationError("token_exchange_missing_access_token")
            access_token = raw_access
            raw_refresh = token_payload.get("refresh_token")
            if isinstance(raw_refresh, str) and raw_refresh:
                refresh_token = raw_refresh
            id_token = token_payload.get("id_token")
            if not isinstance(id_token, str) or not id_token:
                raise DigiLockerVerificationError("token_exchange_missing_id_token")

            jwks = await self._fetch_jwks(discovery)
            subject = verify_id_token(
                id_token,
                jwks,
                client_id=self._client_id(),
                issuer=DIGILOCKER_ISSUER,
            )
            subject_hash = hash_identity_subject(subject, self._hmac_key())
            return DigiLockerVerificationResult(
                provider=DIGILOCKER_PROVIDER,
                issuer=DIGILOCKER_ISSUER,
                subject_hash=subject_hash,
                assurance_level=DIGILOCKER_ASSURANCE_LEVEL,
                verified_at=datetime.now(timezone.utc),
            )
        finally:
            # Tokens are never persisted or returned. Revocation is best effort
            # and must never mask the verification outcome or leak token values.
            if discovery is not None:
                revocation_endpoint = discovery.get("revocation_endpoint")
                if isinstance(revocation_endpoint, str) and revocation_endpoint:
                    if access_token:
                        await self._best_effort_revoke(
                            revocation_endpoint, access_token, "access_token"
                        )
                    if refresh_token:
                        await self._best_effort_revoke(
                            revocation_endpoint, refresh_token, "refresh_token"
                        )

    # ── provider HTTP (pinned official endpoints) ────────────────────────────

    def _client(self) -> httpx.AsyncClient:
        self._assert_transport_allowed()
        return httpx.AsyncClient(
            timeout=_HTTP_TIMEOUT_SECONDS,
            follow_redirects=False,
            transport=self._transport,
        )

    @staticmethod
    def _parse_json(response: httpx.Response, operation: str) -> Any:
        if len(response.content) > _MAX_RESPONSE_BYTES:
            raise DigiLockerVerificationError(f"{operation}_response_too_large")
        try:
            return response.json()
        except (TypeError, ValueError):
            raise DigiLockerVerificationError(f"{operation}_invalid_response") from None

    @staticmethod
    def _check_status(response: httpx.Response, operation: str) -> None:
        if response.status_code == 429 or response.status_code >= 500:
            logger.warning("DigiLocker %s unavailable (HTTP %s)", operation, response.status_code)
            raise DigiLockerUnavailableError(f"{operation}_unavailable")
        if response.status_code < 200 or response.status_code >= 300:
            logger.warning("DigiLocker %s rejected (HTTP %s)", operation, response.status_code)
            raise DigiLockerVerificationError(f"{operation}_rejected")

    async def _get_json(self, url: str, operation: str) -> Any:
        try:
            async with self._client() as client:
                response = await client.get(url, headers={"Accept": "application/json"})
        except httpx.RequestError as exc:
            logger.warning("DigiLocker %s request failed (%s)", operation, type(exc).__name__)
            raise DigiLockerUnavailableError(f"{operation}_network") from None
        self._check_status(response, operation)
        return self._parse_json(response, operation)

    async def _fetch_discovery(self) -> dict[str, Any]:
        document = await self._get_json(DIGILOCKER_DISCOVERY_URL, "discovery")
        return validate_discovery_document(document)

    async def _fetch_jwks(self, discovery: dict[str, Any]) -> Any:
        jwks_uri = discovery.get("jwks_uri")
        if jwks_uri != DIGILOCKER_JWKS_URL:
            raise DigiLockerVerificationError("discovery_jwks_mismatch")
        jwks = await self._get_json(DIGILOCKER_JWKS_URL, "jwks")
        if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
            raise DigiLockerVerificationError("jwks_invalid")
        return jwks

    async def _exchange_code(self, *, code: str, code_verifier: str) -> dict[str, Any]:
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._redirect_uri(),
            "client_id": self._client_id(),
            "client_secret": self._client_secret(),
            "code_verifier": code_verifier,
        }
        try:
            async with self._client() as client:
                response = await client.post(
                    DIGILOCKER_TOKEN_URL,
                    data=data,
                    headers={"Accept": "application/json"},
                )
        except httpx.RequestError as exc:
            logger.warning("DigiLocker token exchange failed (%s)", type(exc).__name__)
            raise DigiLockerUnavailableError("token_exchange_network") from None
        self._check_status(response, "token_exchange")
        payload = self._parse_json(response, "token_exchange")
        if not isinstance(payload, dict):
            raise DigiLockerVerificationError("token_exchange_invalid_response")
        return payload

    async def _best_effort_revoke(self, endpoint: str, token: str, hint: str) -> None:
        try:
            async with self._client() as client:
                await client.post(
                    endpoint,
                    data={
                        "token": token,
                        "token_type_hint": hint,
                        "client_id": self._client_id(),
                        "client_secret": self._client_secret(),
                    },
                    headers={"Accept": "application/json"},
                )
        except Exception as exc:  # noqa: BLE001 - revocation must never break verification
            logger.debug("DigiLocker token revocation best effort failed (%s)", type(exc).__name__)


digilocker_service = DigiLockerService()
