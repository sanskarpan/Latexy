"""Admin Google Search Console SEO/content performance tests (#2068).

Covers configuration validation and fail-closed states, service-account JWT
claims/scope/audience/signature, mocked Google token/sites/searchAnalytics
endpoints, report shaping and bounds, sanitized error mapping, in-memory token
caching, Redis report caching/outage fallback, admin authorization, and secret
or upstream-body redaction. No real Google request or credential is used.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import parse_qs, quote

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis as redis_core
from app.core.config import GOOGLE_SEARCH_CONSOLE_TOKEN_URI, settings
from app.services import search_console_service as sc

PROPERTY = "sc-domain:latexy.xyz"
URL_PROPERTY = "https://latexy.xyz/"
FIXED_TODAY = date(2026, 12, 30)  # Pacific -> finalized data through 2026-12-29
UPSTREAM_SENTINEL = "UPSTREAM_BODY_SENTINEL_DO_NOT_ECHO"
SECRET_SENTINEL = "private-key-secret-sentinel"
ACCESS_TOKEN = "ya29.test-access-token-sentinel"
_REAL_PACIFIC_TODAY = sc.pacific_today


@pytest.fixture(scope="module")
def service_account() -> dict[str, str]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    payload = {
        "type": "service_account",
        "project_id": "latexy-seo-test",
        "private_key_id": "kid-search-console-test",
        "private_key": pem,
        "client_email": "seo-reader@latexy-seo-test.iam.gserviceaccount.com",
        "client_id": "1234567890",
        "token_uri": GOOGLE_SEARCH_CONSOLE_TOKEN_URI,
    }
    encoded = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    return {
        "payload": payload,
        "b64": encoded,
        "pem": pem,
        "public_pem": public_pem,
        "email": payload["client_email"],
        "kid": payload["private_key_id"],
    }


@pytest.fixture(autouse=True)
def _search_console_defaults(monkeypatch: pytest.MonkeyPatch):
    sc.reset_search_console_state()
    monkeypatch.setattr(settings, "GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64", "")
    monkeypatch.setattr(settings, "GOOGLE_SEARCH_CONSOLE_PROPERTY", "")
    monkeypatch.setattr(settings, "GOOGLE_SEARCH_CONSOLE_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(settings, "GOOGLE_SEARCH_CONSOLE_CACHE_SECONDS", 900)
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(redis_core, "redis_cache_client", None)
    monkeypatch.setattr(redis_core.redis_manager, "redis_cache_client", None)
    monkeypatch.setattr(
        sc,
        "pacific_today",
        lambda now=None: FIXED_TODAY if now is None else _REAL_PACIFIC_TODAY(now),
    )
    yield
    sc.reset_search_console_state()


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
    *,
    property_value: str = PROPERTY,
    credentials: str | None = None,
) -> None:
    monkeypatch.setattr(
        settings,
        "GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64",
        service_account["b64"] if credentials is None else credentials,
    )
    monkeypatch.setattr(settings, "GOOGLE_SEARCH_CONSOLE_PROPERTY", property_value)


def _encode_payload(payload: Any) -> str:
    return base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


def _raise(exc: Exception) -> Callable[[httpx.Request], httpx.Response]:
    def side_effect(request: httpx.Request) -> httpx.Response:
        raise exc

    return side_effect


class GoogleMock:
    """Mocked Google OAuth, sites list and searchAnalytics endpoints."""

    def __init__(
        self,
        router: respx.MockRouter,
        property_value: str,
        *,
        rows_by_dimension: dict[str, Any] | None = None,
        token: str = ACCESS_TOKEN,
    ) -> None:
        self.property_value = property_value
        self.rows_by_dimension = rows_by_dimension or {}
        self.token = token
        self.token_response: httpx.Response | Callable[[httpx.Request], httpx.Response] | None = None
        self.sites_response: httpx.Response | Callable[[httpx.Request], httpx.Response] | None = None
        self.query_handler: Callable[[httpx.Request], httpx.Response] | None = None
        self.token_requests: list[httpx.Request] = []
        self.sites_requests: list[httpx.Request] = []
        self.query_requests: list[httpx.Request] = []
        self.query_bodies: list[dict[str, Any]] = []
        self.token_route = router.post(GOOGLE_SEARCH_CONSOLE_TOKEN_URI).mock(
            side_effect=self._token
        )
        self.sites_route = router.get(sc.SITES_URL).mock(side_effect=self._sites)
        self.query_route = router.post(
            url__regex=r"https://www\.googleapis\.com/webmasters/v3/sites/.+/searchAnalytics/query"
        ).mock(side_effect=self._query)

    def _token(self, request: httpx.Request) -> httpx.Response:
        self.token_requests.append(request)
        response = self.token_response
        if isinstance(response, httpx.Response):
            return response
        if response is not None:
            return response(request)
        return httpx.Response(
            200,
            json={
                "access_token": self.token,
                "expires_in": 3599,
                "token_type": "Bearer",
            },
        )

    def _sites(self, request: httpx.Request) -> httpx.Response:
        self.sites_requests.append(request)
        response = self.sites_response
        if isinstance(response, httpx.Response):
            return response
        if response is not None:
            return response(request)
        return httpx.Response(
            200,
            json={
                "siteEntry": [
                    {"siteUrl": self.property_value, "permissionLevel": "siteOwner"}
                ]
            },
        )

    def _query(self, request: httpx.Request) -> httpx.Response:
        self.query_requests.append(request)
        body = json.loads(request.content.decode("utf-8"))
        self.query_bodies.append(body)
        if self.query_handler is not None:
            return self.query_handler(request)
        dimension = str((body.get("dimensions") or ["date"])[0])
        rows = self.rows_by_dimension.get(dimension, [])
        if rows is None:
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"rows": rows})


class _FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.expiries: dict[str, int | None] = {}

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.values[key] = value
        self.expiries[key] = ex


class _BrokenRedis:
    async def get(self, key: str) -> str | None:
        raise ConnectionError("redis unavailable")

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        raise ConnectionError("redis unavailable")


# --------------------------------------------------------------------------- #
#  Configuration validation (pure)
# --------------------------------------------------------------------------- #


def test_config_blank_is_disabled_and_redacts_service_account(
    monkeypatch: pytest.MonkeyPatch, service_account: dict[str, str]
) -> None:
    state = settings.google_search_console_configuration()
    assert state["status"] == "disabled"
    assert state["configured"] is False
    assert state["reason"] is None
    assert settings.google_search_console_configuration_errors() == []

    monkeypatch.setattr(
        settings, "GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64", service_account["b64"]
    )
    assert service_account["pem"].splitlines()[1] not in repr(settings)
    assert service_account["b64"] not in repr(settings)

    _configure(monkeypatch, service_account)
    valid = settings.google_search_console_configuration()
    assert valid["status"] == "configured"
    assert valid["configured"] is True
    assert valid["property"] == PROPERTY
    serialized = json.dumps(valid)
    assert service_account["pem"] not in serialized
    assert service_account["b64"] not in serialized
    assert service_account["email"] not in serialized


def test_config_partial_credentials_or_property_is_explicit_invalid(
    monkeypatch: pytest.MonkeyPatch, service_account: dict[str, str]
) -> None:
    monkeypatch.setattr(
        settings, "GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64", service_account["b64"]
    )
    creds_only = settings.google_search_console_configuration()
    assert creds_only["status"] == "invalid"
    assert creds_only["reason"] == "partial_configuration"
    assert creds_only["missing"] == ["GOOGLE_SEARCH_CONSOLE_PROPERTY"]

    monkeypatch.setattr(settings, "GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64", "")
    monkeypatch.setattr(settings, "GOOGLE_SEARCH_CONSOLE_PROPERTY", PROPERTY)
    property_only = settings.google_search_console_configuration()
    assert property_only["status"] == "invalid"
    assert property_only["reason"] == "partial_configuration"
    assert property_only["missing"] == ["GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64"]

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    errors = settings.google_search_console_configuration_errors()
    assert any("partial configuration" in error for error in errors)
    with pytest.raises(ValueError, match="Search Console configuration is invalid"):
        settings.validate_google_search_console_configuration()


@pytest.mark.parametrize(
    "credentials_factory, property_value, expected_reason",
    [
        (lambda sa: "not-base64!!", PROPERTY, "invalid_service_account"),
        (lambda sa: _encode_payload(["not", "an", "object"]), PROPERTY, "invalid_service_account"),
        (
            lambda sa: _encode_payload({**sa["payload"], "type": "authorized_user"}),
            PROPERTY,
            "invalid_service_account",
        ),
        (
            lambda sa: _encode_payload({**sa["payload"], "client_email": "not-an-email"}),
            PROPERTY,
            "invalid_service_account",
        ),
        (
            lambda sa: _encode_payload({**sa["payload"], "private_key": "not-a-pem"}),
            PROPERTY,
            "invalid_service_account",
        ),
        (
            lambda sa: _encode_payload(
                {**sa["payload"], "token_uri": "https://evil.example/token"}
            ),
            PROPERTY,
            "invalid_token_uri",
        ),
        (
            lambda sa: _encode_payload(
                {**sa["payload"], "token_uri": "http://oauth2.googleapis.com/token"}
            ),
            PROPERTY,
            "invalid_token_uri",
        ),
        (lambda sa: sa["b64"], "not a valid property", "invalid_property"),
        (lambda sa: sa["b64"], "javascript:alert(1)", "invalid_property"),
        (lambda sa: sa["b64"], "", "partial_configuration"),
    ],
)
def test_config_invalid_service_account_or_property_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
    credentials_factory,
    property_value: str,
    expected_reason: str,
) -> None:
    credentials = credentials_factory(service_account)
    _configure(
        monkeypatch,
        service_account,
        property_value=property_value,
        credentials=credentials,
    )
    state = settings.google_search_console_configuration()
    assert state["status"] == "invalid"
    assert state["configured"] is False
    assert state["reason"] == expected_reason
    serialized = json.dumps(state)
    assert service_account["pem"] not in serialized
    assert service_account["b64"] not in serialized
    assert credentials not in serialized

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    errors = settings.google_search_console_configuration_errors()
    assert any("google_search_console" in error for error in errors)
    assert all(service_account["pem"] not in error for error in errors)
    with pytest.raises(ValueError):
        settings.validate_google_search_console_configuration()


@pytest.mark.parametrize(
    "property_value",
    [
        "sc-domain:latexy.xyz",
        "https://latexy.xyz/",
        "https://www.latexy.xyz/pricing",
    ],
)
def test_config_valid_properties_are_configured(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
    property_value: str,
) -> None:
    _configure(monkeypatch, service_account, property_value=property_value)
    state = settings.google_search_console_configuration()
    assert state["status"] == "configured"
    assert state["property"] == property_value
    assert settings.google_search_console_configuration_errors() == []


def test_capability_router_passthrough_policy_for_search_console() -> None:
    from app.middleware.capability_router import PASSTHROUGH_ENDPOINTS

    assert "get_admin_search_console" in PASSTHROUGH_ENDPOINTS[
        "admin_search_console_routes"
    ]


def test_pacific_today_and_window_bounds() -> None:
    # 2026-12-30 03:00 UTC is still 2026-12-29 in Pacific Time.
    assert sc.pacific_today(datetime(2026, 12, 30, 3, 0, tzinfo=timezone.utc)) == date(
        2026, 12, 29
    )
    assert sc.date_window(7, today=date(2026, 12, 30)) == sc.SearchConsoleWindow(
        days=7, start_date="2026-12-23", end_date="2026-12-29"
    )
    assert sc.date_window(30, today=date(2026, 12, 30)).start_date == "2026-11-30"
    assert sc.date_window(90, today=date(2026, 12, 30)) == sc.SearchConsoleWindow(
        days=90, start_date="2026-10-01", end_date="2026-12-29"
    )
    with pytest.raises(sc.SearchConsoleValidationError):
        sc.date_window(14, today=date(2026, 12, 30))


# --------------------------------------------------------------------------- #
#  JWT claims, token exchange, caching and redaction
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_service_assertion_claims_scope_audience_exp_and_token_redaction(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _configure(monkeypatch, service_account)
    caplog.clear()
    caplog.set_level(logging.DEBUG)

    property_value, account = sc._load_configuration()
    assert property_value == PROPERTY
    minted = sc._mint_service_account_assertion(account, now=1_700_000_000)
    header = jwt.get_unverified_header(minted)
    assert header["alg"] == "RS256"
    assert header["typ"] == "JWT"
    assert header["kid"] == service_account["kid"]
    claims = jwt.decode(
        minted,
        service_account["public_pem"],
        algorithms=["RS256"],
        audience=GOOGLE_SEARCH_CONSOLE_TOKEN_URI,
        issuer=service_account["email"],
        options={"verify_exp": False},
    )
    assert claims["iss"] == service_account["email"]
    assert claims["scope"] == sc.WEBMASTERS_READONLY_SCOPE
    assert claims["scope"] == "https://www.googleapis.com/auth/webmasters.readonly"
    assert claims["aud"] == GOOGLE_SEARCH_CONSOLE_TOKEN_URI
    assert claims["iat"] == 1_700_000_000
    assert claims["exp"] == 1_700_003_600
    assert claims["exp"] > claims["iat"]
    assert service_account["pem"] not in minted

    captured: list[httpx.Request] = []
    with respx.mock(assert_all_called=False) as router:
        token_route = router.post(GOOGLE_SEARCH_CONSOLE_TOKEN_URI).mock(
            side_effect=lambda request: (
                captured.append(request)
                or httpx.Response(
                    200,
                    json={
                        "access_token": ACCESS_TOKEN,
                        "expires_in": 3599,
                        "token_type": "Bearer",
                    },
                )
            )
        )
        first = await sc._fetch_access_token(account, timeout=2.0)
        second = await sc._fetch_access_token(account, timeout=2.0)

    assert first == ACCESS_TOKEN and second == ACCESS_TOKEN
    assert token_route.call_count == 1
    token_request = captured[0]
    assert token_request.method == "POST"
    assert str(token_request.url) == GOOGLE_SEARCH_CONSOLE_TOKEN_URI
    form = parse_qs(token_request.content.decode("utf-8"))
    assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
    assert "assertion" in form and len(form["assertion"]) == 1
    sent_assertion = form["assertion"][0]
    sent_claims = jwt.decode(
        sent_assertion,
        service_account["public_pem"],
        algorithms=["RS256"],
        audience=GOOGLE_SEARCH_CONSOLE_TOKEN_URI,
        issuer=service_account["email"],
    )
    assert sent_claims["scope"] == sc.WEBMASTERS_READONLY_SCOPE
    assert 0 < sent_claims["exp"] - sent_claims["iat"] <= 3600
    assert service_account["pem"] not in token_request.content.decode("utf-8")
    assert ACCESS_TOKEN not in caplog.text
    assert service_account["pem"] not in caplog.text
    assert service_account["b64"] not in caplog.text

    sc.reset_search_console_state()
    with respx.mock(assert_all_called=False) as router:
        token_route = router.post(GOOGLE_SEARCH_CONSOLE_TOKEN_URI).mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": ACCESS_TOKEN,
                    "expires_in": 3599,
                    "token_type": "Bearer",
                },
            )
        )
        assert await sc._fetch_access_token(account, timeout=2.0) == ACCESS_TOKEN
        assert token_route.call_count == 1


# --------------------------------------------------------------------------- #
#  Mocked Google success / empty / malformed / bounds / caps
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_service_success_derives_summary_trend_top_rows_and_encodes_property(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    _configure(monkeypatch, service_account, property_value=URL_PROPERTY)
    rows = {
        "date": [
            {
                "keys": ["2026-12-29"],
                "clicks": 10,
                "impressions": 100,
                "ctr": 0.1,
                "position": 2.0,
            },
            {
                "keys": ["2026-12-28"],
                "clicks": 30,
                "impressions": 300,
                "ctr": 0.1,
                "position": 4.0,
            },
        ],
        "query": [
            {
                "keys": ["resume builder"],
                "clicks": 5,
                "impressions": 40,
                "ctr": 0.125,
                "position": 3.2,
            },
            {
                "keys": ["latex resume"],
                "clicks": 20,
                "impressions": 120,
                "ctr": 0.1667,
                "position": 2.5,
            },
        ],
        "page": [
            {
                "keys": ["https://latexy.xyz/pricing"],
                "clicks": 25,
                "impressions": 200,
                "ctr": 0.125,
                "position": 2.1,
            }
        ],
    }
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, URL_PROPERTY, rows_by_dimension=rows)
        report = await sc.get_search_console_report(30)

    assert report["status"] == "ready"
    assert report["configured"] is True
    assert report["property"] == URL_PROPERTY
    assert report["period"] == {
        "days": 30,
        "start_date": "2026-11-30",
        "end_date": "2026-12-29",
        "timezone": "America/Los_Angeles",
        "data_state": "final",
        "search_type": "web",
    }
    assert report["data_through"] == "2026-12-29"
    assert report["cached"] is False
    assert report["summary"] == {
        "clicks": 40,
        "impressions": 400,
        "ctr": 0.1,
        "average_position": 3.5,
    }
    assert len(report["trend"]) == 30
    assert report["trend"][0] == {
        "date": "2026-11-30",
        "clicks": 0,
        "impressions": 0,
        "ctr": 0.0,
        "average_position": None,
    }
    assert report["trend"][-2]["date"] == "2026-12-28"
    assert report["trend"][-2]["clicks"] == 30
    assert report["trend"][-1]["date"] == "2026-12-29"
    assert report["trend"][-1]["average_position"] == 2.0
    assert [row["query"] for row in report["top_queries"]] == [
        "latex resume",
        "resume builder",
    ]
    assert report["top_pages"] == [
        {
            "page": "https://latexy.xyz/pricing",
            "clicks": 25,
            "impressions": 200,
            "ctr": 0.125,
            "average_position": 2.1,
        }
    ]
    assert report["truncated"] == {"top_queries": False, "top_pages": False}
    assert any(
        "Search Console does not provide dwell time." in item
        for item in report["limitations"]
    )

    assert stub.token_route.call_count == 1
    assert stub.sites_route.call_count == 1
    assert stub.query_route.call_count == 3
    assert stub.token_requests[0].method == "POST"
    assert stub.sites_requests[0].headers["authorization"] == f"Bearer {ACCESS_TOKEN}"
    encoded = quote(URL_PROPERTY, safe="")
    assert encoded == "https%3A%2F%2Flatexy.xyz%2F"
    for request in stub.query_requests:
        assert request.headers["authorization"] == f"Bearer {ACCESS_TOKEN}"
        assert f"/sites/{encoded}/searchAnalytics/query" in request.url.raw_path.decode(
            "ascii"
        )
    assert [body["dimensions"] for body in stub.query_bodies] == [
        ["date"],
        ["query"],
        ["page"],
    ]
    for body in stub.query_bodies:
        assert body["startDate"] == "2026-11-30"
        assert body["endDate"] == "2026-12-29"
        assert body["dataState"] == "final"
        assert body["type"] == "web"
        assert body["startRow"] == 0
    assert stub.query_bodies[0]["rowLimit"] == 30
    assert stub.query_bodies[1]["rowLimit"] == sc.TOP_ROWS + 1
    assert stub.query_bodies[2]["rowLimit"] == sc.TOP_ROWS + 1

    serialized = json.dumps(report)
    assert ACCESS_TOKEN not in serialized
    assert service_account["pem"] not in serialized
    assert service_account["b64"] not in serialized


@pytest.mark.asyncio
async def test_service_encodes_sc_domain_property_in_site_url_path(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    _configure(monkeypatch, service_account, property_value=PROPERTY)
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY, rows_by_dimension={})
        report = await sc.get_search_console_report(7)
    assert report["property"] == PROPERTY
    encoded = quote(PROPERTY, safe="")
    assert encoded == "sc-domain%3Alatexy.xyz"
    for request in stub.query_requests:
        assert f"/sites/{encoded}/searchAnalytics/query" in request.url.raw_path.decode(
            "ascii"
        )


@pytest.mark.asyncio
async def test_service_empty_response_is_ready_with_zero_trend(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    _configure(monkeypatch, service_account)
    rows = {"date": None, "query": None, "page": None}
    with respx.mock(assert_all_called=False) as router:
        GoogleMock(router, PROPERTY, rows_by_dimension=rows)
        report = await sc.get_search_console_report(7)
    assert report["status"] == "ready"
    assert report["summary"] == {
        "clicks": 0,
        "impressions": 0,
        "ctr": 0.0,
        "average_position": None,
    }
    assert len(report["trend"]) == 7
    assert all(
        row["clicks"] == 0
        and row["impressions"] == 0
        and row["ctr"] == 0.0
        and row["average_position"] is None
        for row in report["trend"]
    )
    assert report["top_queries"] == []
    assert report["top_pages"] == []
    assert report["truncated"] == {"top_queries": False, "top_pages": False}
    assert report["data_through"] == "2026-12-29"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"not-json"),
        httpx.Response(200, json={"rows": "not-a-list"}),
        httpx.Response(200, json={"rows": [{"keys": ["2026-12-29"]}]}),
        httpx.Response(
            200,
            json={
                "rows": [
                    {
                        "keys": ["2026-12-29"],
                        "clicks": "10",
                        "impressions": 100,
                        "position": 1.0,
                    }
                ]
            },
        ),
        httpx.Response(
            200,
            json={
                "rows": [
                    {
                        "keys": ["2026-12-29"],
                        "clicks": -1,
                        "impressions": 100,
                        "position": 1.0,
                    }
                ]
            },
        ),
        httpx.Response(
            200,
            json={
                "rows": [
                    {
                        "keys": ["2026-12-29"],
                        "clicks": 1,
                        "impressions": sc.MAX_METRIC_VALUE + 1,
                        "position": 1.0,
                    }
                ]
            },
        ),
        httpx.Response(
            200,
            json={
                "rows": [
                    {
                        "keys": ["2026-12-29"],
                        "clicks": 1,
                        "impressions": 10,
                        "ctr": 1.2,
                        "position": 1.0,
                    }
                ]
            },
        ),
        httpx.Response(
            200,
            json={
                "rows": [
                    {
                        "keys": ["2026-12-29"],
                        "clicks": 1,
                        "impressions": 10,
                        "position": 1001,
                    }
                ]
            },
        ),
        httpx.Response(
            200,
            json={
                "rows": [
                    {"keys": ["2026-12-29"], "clicks": 1, "impressions": 10}
                ]
            },
        ),
        httpx.Response(
            200,
            content=(
                '{"rows":[{"keys":["2026-12-29"],"clicks":NaN,'
                '"impressions":10,"position":1}]}'
            ).encode("utf-8"),
        ),
        httpx.Response(
            200,
            content=(
                '{"rows":[{"keys":["2026-12-29"],"clicks":1,'
                '"impressions":Infinity,"position":1}]}'
            ).encode("utf-8"),
        ),
    ],
)
@pytest.mark.asyncio
async def test_service_rejects_malformed_or_out_of_bounds_rows(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
    response: httpx.Response,
) -> None:
    _configure(monkeypatch, service_account)
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY)
        stub.query_handler = lambda request: response
        with pytest.raises(sc.SearchConsoleError) as exc:
            await sc.get_search_console_report(7)
    assert exc.value.code == "upstream_unavailable"
    assert UPSTREAM_SENTINEL not in str(exc.value)


@pytest.mark.parametrize("bad_date", ["2026-12-30", "2026-12-22", "2026-12-99", "not-a-date"])
@pytest.mark.asyncio
async def test_service_rejects_upstream_dates_outside_window(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
    bad_date: str,
) -> None:
    _configure(monkeypatch, service_account)
    rows = {
        "date": [
            {
                "keys": [bad_date],
                "clicks": 1,
                "impressions": 10,
                "position": 1.0,
            }
        ]
    }
    with respx.mock(assert_all_called=False) as router:
        GoogleMock(router, PROPERTY, rows_by_dimension=rows)
        with pytest.raises(sc.SearchConsoleError) as exc:
            await sc.get_search_console_report(7)
    assert exc.value.code == "upstream_unavailable"


@pytest.mark.parametrize(
    "days, expected_start, expected_end",
    [
        (7, "2026-12-23", "2026-12-29"),
        (30, "2026-11-30", "2026-12-29"),
        (90, "2026-10-01", "2026-12-29"),
    ],
)
@pytest.mark.asyncio
async def test_service_queries_exact_date_window_for_each_range(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
    days: int,
    expected_start: str,
    expected_end: str,
) -> None:
    _configure(monkeypatch, service_account)
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY, rows_by_dimension={})
        report = await sc.get_search_console_report(days)
    assert report["period"]["days"] == days
    assert report["period"]["start_date"] == expected_start
    assert report["period"]["end_date"] == expected_end
    assert len(report["trend"]) == days
    assert all(body["startDate"] == expected_start for body in stub.query_bodies)
    assert all(body["endDate"] == expected_end for body in stub.query_bodies)


@pytest.mark.asyncio
async def test_service_caps_top_rows_and_flags_truncation(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    _configure(monkeypatch, service_account)
    query_rows = [
        {
            "keys": [f"query {index}"],
            "clicks": index,
            "impressions": index * 10,
            "position": 2.0,
        }
        for index in range(1, 26)
    ]
    page_rows = [
        {
            "keys": [f"https://latexy.xyz/page-{index}"],
            "clicks": index,
            "impressions": index * 10,
            "position": 3.0,
        }
        for index in range(1, 26)
    ]
    rows = {"date": [], "query": query_rows, "page": page_rows}
    with respx.mock(assert_all_called=False) as router:
        GoogleMock(router, PROPERTY, rows_by_dimension=rows)
        report = await sc.get_search_console_report(7)
    assert len(report["top_queries"]) == sc.TOP_ROWS
    assert len(report["top_pages"]) == sc.TOP_ROWS
    assert report["truncated"] == {"top_queries": True, "top_pages": True}
    assert report["top_queries"][0]["query"] == "query 25"
    assert report["top_queries"][-1]["query"] == "query 6"
    assert report["top_pages"][0]["page"] == "https://latexy.xyz/page-25"


@pytest.mark.asyncio
async def test_service_rejects_oversized_upstream_row_list(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    _configure(monkeypatch, service_account)
    rows = {
        "date": [
            {
                "keys": ["2026-12-29"],
                "clicks": 1,
                "impressions": 10,
                "position": 1.0,
            }
            for _ in range(sc.MAX_UPSTREAM_ROWS + 1)
        ]
    }
    with respx.mock(assert_all_called=False) as router:
        GoogleMock(router, PROPERTY, rows_by_dimension=rows)
        with pytest.raises(sc.SearchConsoleError) as exc:
            await sc.get_search_console_report(7)
    assert exc.value.code == "upstream_unavailable"


@pytest.mark.asyncio
async def test_service_rejects_duplicate_dates_and_malformed_site_list(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    _configure(monkeypatch, service_account)
    duplicate_date = {
        "keys": ["2026-12-29"],
        "clicks": 1,
        "impressions": 10,
        "position": 1.0,
    }
    with respx.mock(assert_all_called=False) as router:
        GoogleMock(
            router,
            PROPERTY,
            rows_by_dimension={"date": [duplicate_date, duplicate_date]},
        )
        with pytest.raises(sc.SearchConsoleError) as exc:
            await sc.get_search_console_report(7)
    assert exc.value.code == "upstream_unavailable"

    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY)
        stub.sites_response = httpx.Response(200, json={"siteEntry": "bad"})
        with pytest.raises(sc.SearchConsoleError) as exc:
            await sc.get_search_console_report(7)
    assert exc.value.code == "upstream_unavailable"


# --------------------------------------------------------------------------- #
#  Property verification and sanitized upstream error mapping
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_service_requires_property_in_sites_list(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    _configure(monkeypatch, service_account)
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY)
        stub.sites_response = httpx.Response(
            200,
            json={
                "siteEntry": [
                    {"siteUrl": "https://other.example/", "permissionLevel": "siteOwner"}
                ]
            },
        )
        with pytest.raises(sc.SearchConsoleError) as exc:
            await sc.get_search_console_report(30)
    assert exc.value.code == "permission_denied"
    assert stub.query_route.call_count == 0


@pytest.mark.asyncio
async def test_service_fails_closed_when_permission_level_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    _configure(monkeypatch, service_account)
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY)
        stub.sites_response = httpx.Response(
            200,
            json={"siteEntry": [{"siteUrl": PROPERTY}]},
        )
        with pytest.raises(sc.SearchConsoleError) as exc:
            await sc.get_search_console_report(30)
    assert exc.value.code == "permission_denied"
    assert stub.query_route.call_count == 0


@pytest.mark.parametrize(
    "status_code, expected_code",
    [
        (400, "permission_denied"),
        (401, "permission_denied"),
        (403, "permission_denied"),
        (429, "rate_limited"),
        (500, "upstream_unavailable"),
        (503, "upstream_unavailable"),
        (302, "upstream_unavailable"),
    ],
)
@pytest.mark.asyncio
async def test_service_maps_token_errors_safely(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
    status_code: int,
    expected_code: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _configure(monkeypatch, service_account)
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY)
        stub.token_response = httpx.Response(
            status_code, text=f"{UPSTREAM_SENTINEL} {SECRET_SENTINEL}"
        )
        with pytest.raises(sc.SearchConsoleError) as exc:
            await sc.get_search_console_report(7)
    assert exc.value.code == expected_code
    assert UPSTREAM_SENTINEL not in str(exc.value)
    assert SECRET_SENTINEL not in str(exc.value)
    assert UPSTREAM_SENTINEL not in caplog.text
    assert SECRET_SENTINEL not in caplog.text
    assert stub.sites_route.call_count == 0
    assert stub.query_route.call_count == 0


@pytest.mark.parametrize("failing_scope", ["token", "sites", "query"])
@pytest.mark.asyncio
async def test_service_maps_timeouts_to_fixed_timeout_code(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
    failing_scope: str,
) -> None:
    _configure(monkeypatch, service_account)
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY)
        if failing_scope == "token":
            stub.token_response = _raise(httpx.ReadTimeout(f"{UPSTREAM_SENTINEL} timeout"))
        elif failing_scope == "sites":
            stub.sites_response = _raise(httpx.ReadTimeout(f"{UPSTREAM_SENTINEL} timeout"))
        else:
            stub.query_handler = _raise(httpx.ReadTimeout(f"{UPSTREAM_SENTINEL} timeout"))
        with pytest.raises(sc.SearchConsoleError) as exc:
            await sc.get_search_console_report(7)
    assert exc.value.code == "timeout"
    assert UPSTREAM_SENTINEL not in str(exc.value)


@pytest.mark.parametrize(
    "failing_scope, status_code, expected_code",
    [
        ("sites", 403, "permission_denied"),
        ("sites", 429, "rate_limited"),
        ("sites", 503, "upstream_unavailable"),
        ("query", 401, "permission_denied"),
        ("query", 403, "permission_denied"),
        ("query", 429, "rate_limited"),
        ("query", 500, "upstream_unavailable"),
    ],
)
@pytest.mark.asyncio
async def test_service_maps_sites_and_query_errors_without_leaking_body(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
    failing_scope: str,
    status_code: int,
    expected_code: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _configure(monkeypatch, service_account)
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    error_body = httpx.Response(
        status_code, text=f"{UPSTREAM_SENTINEL} {ACCESS_TOKEN} {SECRET_SENTINEL}"
    )
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY)
        if failing_scope == "sites":
            stub.sites_response = error_body
        else:
            stub.query_handler = lambda request: error_body
        with pytest.raises(sc.SearchConsoleError) as exc:
            await sc.get_search_console_report(7)
    assert exc.value.code == expected_code
    assert UPSTREAM_SENTINEL not in str(exc.value)
    assert ACCESS_TOKEN not in str(exc.value)
    assert UPSTREAM_SENTINEL not in caplog.text
    assert ACCESS_TOKEN not in caplog.text
    assert SECRET_SENTINEL not in caplog.text
    assert stub.query_route.call_count == (0 if failing_scope == "sites" else 1)


@pytest.mark.parametrize(
    "token_response",
    [
        httpx.Response(200, content=b"not-json"),
        httpx.Response(200, json={"access_token": "", "expires_in": 3599}),
        httpx.Response(200, json={"access_token": ["bad"], "expires_in": 3599}),
        httpx.Response(
            200,
            json={"access_token": ACCESS_TOKEN, "expires_in": "3600", "token_type": "Bearer"},
        ),
        httpx.Response(
            200,
            json={"access_token": ACCESS_TOKEN, "expires_in": 3600, "token_type": "Mac"},
        ),
    ],
)
@pytest.mark.asyncio
async def test_service_rejects_malformed_token_responses(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
    token_response: httpx.Response,
) -> None:
    _configure(monkeypatch, service_account)
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY)
        stub.token_response = token_response
        with pytest.raises(sc.SearchConsoleError) as exc:
            await sc.get_search_console_report(7)
    assert exc.value.code == "upstream_unavailable"
    assert stub.sites_route.call_count == 0


# --------------------------------------------------------------------------- #
#  Disabled / invalid fail-closed service behavior
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_service_disabled_and_invalid_make_no_outbound_request(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    with respx.mock(assert_all_called=False) as router:
        token_route = router.post(GOOGLE_SEARCH_CONSOLE_TOKEN_URI).mock(
            side_effect=AssertionError("no outbound in disabled state")
        )
        sites_route = router.get(sc.SITES_URL).mock(
            side_effect=AssertionError("no outbound in disabled state")
        )
        query_route = router.post(
            url__regex=r"https://www\.googleapis\.com/webmasters/v3/sites/.+/searchAnalytics/query"
        ).mock(side_effect=AssertionError("no outbound in disabled state"))

        with pytest.raises(sc.SearchConsoleNotConfigured):
            await sc.get_search_console_report(30)
        assert token_route.call_count == 0
        assert sites_route.call_count == 0
        assert query_route.call_count == 0

        monkeypatch.setattr(
            settings, "GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64", service_account["b64"]
        )
        with pytest.raises(sc.SearchConsoleInvalidConfiguration):
            await sc.get_search_console_report(30)
        assert token_route.call_count == 0
        assert sites_route.call_count == 0
        assert query_route.call_count == 0

        monkeypatch.setattr(settings, "GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64", "bad!!")
        monkeypatch.setattr(settings, "GOOGLE_SEARCH_CONSOLE_PROPERTY", PROPERTY)
        with pytest.raises(sc.SearchConsoleInvalidConfiguration):
            await sc.get_search_console_report(30)
        assert token_route.call_count == 0
        assert sites_route.call_count == 0
        assert query_route.call_count == 0

    disabled = sc.not_configured_report(30)
    assert disabled["status"] == "not_configured"
    assert disabled["configured"] is False
    assert disabled["property"] is None
    assert disabled["days"] == 30
    assert any("dwell time" in item for item in disabled["limitations"])


# --------------------------------------------------------------------------- #
#  Redis report cache and outage fallback
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_cache_hit_uses_property_hash_range_and_ttl_without_upstream_calls(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    _configure(monkeypatch, service_account)
    fake = _FakeRedis()
    monkeypatch.setattr(redis_core, "redis_cache_client", fake)
    monkeypatch.setattr(redis_core.redis_manager, "redis_cache_client", fake)
    rows = {
        "date": [
            {
                "keys": ["2026-12-29"],
                "clicks": 3,
                "impressions": 30,
                "position": 1.5,
            }
        ]
    }
    expected_key = sc.report_cache_key(PROPERTY, 30)
    assert expected_key == (
        "latexy:admin:search_console:v1:"
        + hashlib.sha256(PROPERTY.encode()).hexdigest()
        + ":30"
    )
    assert PROPERTY not in expected_key
    assert expected_key != sc.report_cache_key(PROPERTY, 7)

    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY, rows_by_dimension=rows)
        first = await sc.get_search_console_report(30)
        assert first["cached"] is False
        assert expected_key in fake.values
        assert fake.expiries[expected_key] == 900
        stored = fake.values[expected_key]
        assert ACCESS_TOKEN not in stored
        assert service_account["pem"] not in stored
        assert service_account["b64"] not in stored
        calls_after_first = (
            stub.token_route.call_count,
            stub.sites_route.call_count,
            stub.query_route.call_count,
        )
        assert calls_after_first == (1, 1, 3)

        # A report cache hit must not need even a token refresh or any upstream I/O.
        sc.reset_search_console_state()
        second = await sc.get_search_console_report(30)
        assert second["cached"] is True
        assert second["property"] == first["property"]
        assert second["summary"] == first["summary"]
        assert (
            stub.token_route.call_count,
            stub.sites_route.call_count,
            stub.query_route.call_count,
        ) == calls_after_first


@pytest.mark.asyncio
async def test_redis_outage_degrades_to_live_report(
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    _configure(monkeypatch, service_account)
    broken = _BrokenRedis()
    monkeypatch.setattr(redis_core, "redis_cache_client", broken)
    monkeypatch.setattr(redis_core.redis_manager, "redis_cache_client", broken)
    rows = {
        "date": [
            {
                "keys": ["2026-12-29"],
                "clicks": 2,
                "impressions": 20,
                "position": 2.0,
            }
        ]
    }
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY, rows_by_dimension=rows)
        first = await sc.get_search_console_report(7)
        second = await sc.get_search_console_report(7)
    assert first["status"] == "ready" and first["cached"] is False
    assert second["status"] == "ready" and second["cached"] is False
    assert first["summary"]["clicks"] == 2
    # Token stays cached in memory; report cache outage still refetches upstream.
    assert stub.token_route.call_count == 1
    assert stub.sites_route.call_count == 2
    assert stub.query_route.call_count == 6


# --------------------------------------------------------------------------- #
#  API route auth and safe status/error responses (database-backed)
# --------------------------------------------------------------------------- #


BASE = datetime.now(timezone.utc)


async def _create_user(
    db: AsyncSession, *, role: str = "user"
) -> tuple[str, dict[str, str]]:
    user_id = str(uuid.uuid4())
    email = f"test_admin_search_console_{user_id.replace('-', '')}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, created_at, updated_at) "
            "VALUES (:id, :email, 'Search Console User', :role, true, 'pro', 'active', false, :now, :now)"
        ),
        {"id": user_id, "email": email, "role": role, "now": BASE},
    )
    token = f"test_sess_admin_search_console_{uuid.uuid4().hex}"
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


async def _admin_headers(db: AsyncSession) -> dict[str, str]:
    _, headers = await _create_user(db, role="admin")
    return headers


@pytest.mark.asyncio
async def test_route_auth_401_403_and_disabled_200_no_outbound(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    with respx.mock(assert_all_called=False) as router:
        token_route = router.post(GOOGLE_SEARCH_CONSOLE_TOKEN_URI).mock(
            side_effect=AssertionError("disabled route must not call Google")
        )
        sites_route = router.get(sc.SITES_URL).mock(
            side_effect=AssertionError("disabled route must not call Google")
        )
        query_route = router.post(
            url__regex=r"https://www\.googleapis\.com/webmasters/v3/sites/.+/searchAnalytics/query"
        ).mock(side_effect=AssertionError("disabled route must not call Google"))

        anonymous = await client.get("/admin/analytics/search-console?days=30")
        assert anonymous.status_code == 401

        _, user_headers = await _create_user(db_session, role="user")
        forbidden = await client.get(
            "/admin/analytics/search-console?days=30", headers=user_headers
        )
        assert forbidden.status_code == 403, forbidden.text

        admin_headers = await _admin_headers(db_session)
        disabled = await client.get(
            "/admin/analytics/search-console?days=7", headers=admin_headers
        )
        assert disabled.status_code == 200, disabled.text
        assert disabled.headers.get("cache-control") == "no-store"
        body = disabled.json()
        assert body["status"] == "not_configured"
        assert body["configured"] is False
        assert body["reason"] == "disabled"
        assert body["property"] is None
        assert body["days"] == 7
        assert any("dwell time" in item for item in body["limitations"])
        assert token_route.call_count == 0
        assert sites_route.call_count == 0
        assert query_route.call_count == 0


@pytest.mark.asyncio
async def test_route_invalid_configuration_and_days_validation_fail_closed(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    admin_headers = await _admin_headers(db_session)
    with respx.mock(assert_all_called=False) as router:
        token_route = router.post(GOOGLE_SEARCH_CONSOLE_TOKEN_URI).mock(
            side_effect=AssertionError("invalid config must not call Google")
        )
        sites_route = router.get(sc.SITES_URL).mock(
            side_effect=AssertionError("invalid config must not call Google")
        )
        monkeypatch.setattr(settings, "GOOGLE_SEARCH_CONSOLE_PROPERTY", PROPERTY)
        partial_config = await client.get(
            "/admin/analytics/search-console?days=30", headers=admin_headers
        )
        assert partial_config.status_code == 503, partial_config.text
        detail = partial_config.json()["detail"]
        assert detail["code"] == "invalid_configuration"
        assert detail["status"] == "invalid"
        assert service_account["pem"] not in partial_config.text
        assert service_account["b64"] not in partial_config.text
        assert token_route.call_count == 0
        assert sites_route.call_count == 0

        monkeypatch.setattr(
            settings, "GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64", "bad-base64!!"
        )
        invalid_key = await client.get(
            "/admin/analytics/search-console?days=30", headers=admin_headers
        )
        assert invalid_key.status_code == 503
        assert invalid_key.json()["detail"]["code"] == "invalid_configuration"
        assert token_route.call_count == 0
        assert sites_route.call_count == 0

    _configure(monkeypatch, service_account)
    bad_days = await client.get(
        "/admin/analytics/search-console?days=14", headers=admin_headers
    )
    assert bad_days.status_code == 422


@pytest.mark.asyncio
async def test_route_ready_report_and_redis_cache_never_leak_secrets(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
) -> None:
    _configure(monkeypatch, service_account)
    fake = _FakeRedis()
    monkeypatch.setattr(redis_core, "redis_cache_client", fake)
    monkeypatch.setattr(redis_core.redis_manager, "redis_cache_client", fake)
    admin_headers = await _admin_headers(db_session)
    rows = {
        "date": [
            {
                "keys": ["2026-12-29"],
                "clicks": 4,
                "impressions": 40,
                "ctr": 0.1,
                "position": 1.25,
            }
        ],
        "query": [
            {
                "keys": ["latex resume"],
                "clicks": 4,
                "impressions": 40,
                "ctr": 0.1,
                "position": 1.25,
                "email": f"{UPSTREAM_SENTINEL}@example.com",
            }
        ],
        "page": [
            {
                "keys": ["https://latexy.xyz/"],
                "clicks": 4,
                "impressions": 40,
                "ctr": 0.1,
                "position": 1.25,
                "secret": SECRET_SENTINEL,
            }
        ],
    }
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY, rows_by_dimension=rows)
        first = await client.get(
            "/admin/analytics/search-console?days=30", headers=admin_headers
        )
        assert first.status_code == 200, first.text
        first_body = first.json()
        assert first_body["status"] == "ready"
        assert first_body["property"] == PROPERTY
        assert first_body["period"]["days"] == 30
        assert first_body["period"]["start_date"] == "2026-11-30"
        assert first_body["period"]["end_date"] == "2026-12-29"
        assert first_body["data_through"] == "2026-12-29"
        assert first_body["cached"] is False
        assert first_body["summary"]["clicks"] == 4
        assert len(first_body["trend"]) == 30
        assert first_body["top_queries"][0]["query"] == "latex resume"
        assert first_body["top_pages"][0]["page"] == "https://latexy.xyz/"
        assert UPSTREAM_SENTINEL not in first.text
        assert SECRET_SENTINEL not in first.text
        assert ACCESS_TOKEN not in first.text
        assert service_account["pem"] not in first.text
        assert service_account["b64"] not in first.text

        calls_after_first = (
            stub.token_route.call_count,
            stub.sites_route.call_count,
            stub.query_route.call_count,
        )
        second = await client.get(
            "/admin/analytics/search-console?days=30", headers=admin_headers
        )
        assert second.status_code == 200, second.text
        assert second.json()["cached"] is True
        assert (
            stub.token_route.call_count,
            stub.sites_route.call_count,
            stub.query_route.call_count,
        ) == calls_after_first


@pytest.mark.asyncio
async def test_route_upstream_error_is_sanitized_and_has_no_secret(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    service_account: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _configure(monkeypatch, service_account)
    admin_headers = await _admin_headers(db_session)
    caplog.clear()
    caplog.set_level(logging.DEBUG)
    with respx.mock(assert_all_called=False) as router:
        stub = GoogleMock(router, PROPERTY)
        stub.query_handler = lambda request: httpx.Response(
            500, text=f"{UPSTREAM_SENTINEL} {ACCESS_TOKEN} {SECRET_SENTINEL}"
        )
        failed = await client.get(
            "/admin/analytics/search-console?days=30", headers=admin_headers
        )
    assert failed.status_code == 502, failed.text
    detail = failed.json()["detail"]
    assert detail["code"] == "upstream_unavailable"
    assert UPSTREAM_SENTINEL not in failed.text
    assert ACCESS_TOKEN not in failed.text
    assert SECRET_SENTINEL not in failed.text
    assert service_account["pem"] not in failed.text
    assert service_account["b64"] not in failed.text
    assert UPSTREAM_SENTINEL not in caplog.text
    assert ACCESS_TOKEN not in caplog.text
    assert service_account["pem"] not in caplog.text
    assert stub.token_route.call_count == 1
