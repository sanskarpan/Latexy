"""Focused tests for resolve_tenant_origin_hostname first-party fast path."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.middleware import tenant_middleware


def _tenant(slug: str) -> MagicMock:
    tenant = MagicMock()
    tenant.id = "tenant-id"
    tenant.slug = slug
    tenant.name = "Example Tenant"
    tenant.logo_url = None
    tenant.primary_color = "#6d28d9"
    tenant.custom_domain = None
    tenant.plan_id = "agency"
    tenant.max_members = 50
    return tenant


def _session_factory(tenant: MagicMock):
    class Result:
        @staticmethod
        def scalar_one_or_none():
            return tenant

    class Session:
        async def execute(self, _statement):
            return Result()

    @asynccontextmanager
    async def session_context():
        yield Session()

    return session_context


class TestResolveTenantOriginHostnameFirstParty:
    @pytest.mark.parametrize(
        "hostname",
        [
            "latexy.xyz",
            "www.latexy.xyz",
            "latexy.io",
            "www.latexy.io",
            "localhost",
            "127.0.0.1",
            "app.vercel.app",
            "latexy-frontend-tau.vercel.app",
            "preview.modal.run",
            "LATEXY.XYZ",
            "WWW.LATEXY.XYZ.",
            "LocalHost.",
            "  latexy.xyz.  ",
            "",
            "   ",
        ],
    )
    async def test_first_party_hosts_skip_cache_and_database(self, hostname):
        cache_get = AsyncMock()
        cache_set = AsyncMock()
        session_factory = MagicMock()
        with (
            patch.object(tenant_middleware, "_cache_get", cache_get),
            patch.object(tenant_middleware, "_cache_set", cache_set),
            patch.object(tenant_middleware, "get_async_db_session", session_factory),
        ):
            result = await tenant_middleware.resolve_tenant_origin_hostname(hostname)

        assert result is None
        cache_get.assert_not_awaited()
        cache_set.assert_not_awaited()
        session_factory.assert_not_called()


class TestResolveTenantOriginHostnameTenants:
    async def test_official_subdomain_resolves_slug_with_normalization(self):
        tenant = _tenant("myuni")
        cache_get = AsyncMock(return_value=tenant_middleware._CACHE_MISS)
        cache_set = AsyncMock()
        session_factory = MagicMock(side_effect=_session_factory(tenant))
        with (
            patch.object(tenant_middleware, "_cache_get", cache_get),
            patch.object(tenant_middleware, "_cache_set", cache_set),
            patch.object(tenant_middleware, "get_async_db_session", session_factory),
        ):
            result = await tenant_middleware.resolve_tenant_origin_hostname("MyUni.LATEXY.IO.")

        assert result is not None
        assert result["slug"] == "myuni"
        cache_get.assert_awaited_once_with("tenant:slug:myuni")
        cache_set.assert_awaited_once_with("tenant:slug:myuni", tenant_middleware._serialize(tenant))
        session_factory.assert_called_once()

    async def test_verified_custom_domain_resolves_with_normalization(self):
        tenant = _tenant("acme")
        cache_get = AsyncMock(return_value=tenant_middleware._CACHE_MISS)
        cache_set = AsyncMock()
        session_factory = MagicMock(side_effect=_session_factory(tenant))
        with (
            patch.object(tenant_middleware, "_cache_get", cache_get),
            patch.object(tenant_middleware, "_cache_set", cache_set),
            patch.object(tenant_middleware, "get_async_db_session", session_factory),
        ):
            result = await tenant_middleware.resolve_tenant_origin_hostname(" CV.Example.edu. ")

        assert result is not None
        assert result["slug"] == "acme"
        cache_get.assert_awaited_once_with("tenant:domain:cv.example.edu")
        cache_set.assert_awaited_once_with("tenant:domain:cv.example.edu", tenant_middleware._serialize(tenant))
        session_factory.assert_called_once()

    async def test_first_party_origin_gets_no_dynamic_cors(self):
        from starlette.requests import Request as StarletteRequest
        from starlette.responses import Response

        request = StarletteRequest(
            {
                "type": "http",
                "method": "OPTIONS",
                "path": "/health",
                "headers": [
                    (b"origin", b"https://latexy.xyz"),
                    (b"access-control-request-method", b"GET"),
                ],
                "query_string": b"",
            }
        )
        next_handler = AsyncMock(return_value=Response(status_code=200))
        cache_get = AsyncMock()
        session_factory = MagicMock()
        with (
            patch.object(tenant_middleware, "_cache_get", cache_get),
            patch.object(tenant_middleware, "get_async_db_session", session_factory),
        ):
            response = await tenant_middleware.VerifiedTenantCORSMiddleware(MagicMock()).dispatch(request, next_handler)

        assert "access-control-allow-origin" not in response.headers
        next_handler.assert_awaited_once()
        cache_get.assert_not_awaited()
        session_factory.assert_not_called()

    async def test_csrf_does_not_treat_first_party_origin_as_verified_tenant(self):
        from app.middleware.csrf import _is_verified_custom_origin

        cache_get = AsyncMock()
        session_factory = MagicMock()
        with (
            patch.object(tenant_middleware, "_cache_get", cache_get),
            patch.object(tenant_middleware, "get_async_db_session", session_factory),
        ):
            verified = await _is_verified_custom_origin("https://latexy.xyz")

        assert verified is False
        cache_get.assert_not_awaited()
        session_factory.assert_not_called()
