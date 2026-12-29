"""Admin provider status feeds: allowlisting, timeouts, caching and authz."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
import pytest
import respx
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import provider_status_service as status_service

UPSTASH_URL = "https://status.upstash.com/api/v2/summary.json"
RESEND_URL = "https://resend-status.com/api/v2/summary.json"
MODAL_URL = "https://status.modal.com/index.json"

PROVIDER_KEYS = ["dodo", "modal", "neon", "upstash", "resend"]
STATUS_VALUES = {"operational", "degraded", "outage", "maintenance", "unknown"}


def _provider(snapshot: dict, key: str) -> dict:
    return next(provider for provider in snapshot["providers"] if provider["key"] == key)


def _upstash_payload(*, indicator: str = "none", incidents: list | None = None) -> dict:
    return {
        "page": {"name": "Upstash Status"},
        "status": {"indicator": indicator, "description": "Status"},
        "components": [{"name": "Redis Global", "status": "operational"}],
        "incidents": incidents or [],
    }


def _resend_payload(*, indicator: str = "none", incidents: list | None = None) -> dict:
    return {
        "page": {"name": "Resend"},
        "status": {"indicator": indicator, "description": "Status"},
        "components": [{"name": "Single Email", "status": "operational"}],
        "incidents": incidents or [],
    }


def _modal_payload(*, aggregate_state: str = "operational", reports: list | None = None) -> dict:
    return {
        "data": {
            "id": "156980",
            "type": "status_page",
            "attributes": {"aggregate_state": aggregate_state},
        },
        "included": [
            {
                "type": "status_page_resource",
                "attributes": {"public_name": "Functions", "status": aggregate_state},
            },
            *(reports or []),
        ],
    }


def _mock_healthy_feeds(router: respx.MockRouter) -> None:
    router.get(UPSTASH_URL).mock(
        return_value=httpx.Response(200, json=_upstash_payload())
    )
    router.get(RESEND_URL).mock(
        return_value=httpx.Response(200, json=_resend_payload())
    )
    router.get(MODAL_URL).mock(
        return_value=httpx.Response(200, json=_modal_payload())
    )


@pytest.fixture(autouse=True)
def _clear_provider_cache(monkeypatch: pytest.MonkeyPatch):
    from app.core import redis as redis_core

    status_service.reset_provider_status_cache()
    for key in ("DODO", "MODAL", "NEON", "UPSTASH", "RESEND"):
        for prefix in ("PROVIDER_STATUS_FEED_", "PROVIDER_STATUS_URL_"):
            monkeypatch.delenv(f"{prefix}{key}", raising=False)
    monkeypatch.setattr(redis_core, "redis_cache_client", None)
    monkeypatch.setattr(redis_core.redis_manager, "redis_cache_client", None)
    monkeypatch.setenv("DODO_API_KEY", "dodo-secret-sentinel")
    monkeypatch.setenv("RESEND_API_KEY", "resend-secret-sentinel")
    yield
    status_service.reset_provider_status_cache()


async def test_all_providers_returned_with_unknown_fallbacks() -> None:
    with respx.mock(assert_all_called=True) as router:
        _mock_healthy_feeds(router)
        snapshot = await status_service.get_provider_statuses()

    assert snapshot["cached"] is False
    assert datetime.fromisoformat(snapshot["generated_at"])
    assert [provider["key"] for provider in snapshot["providers"]] == PROVIDER_KEYS
    for provider in snapshot["providers"]:
        assert provider["status"] in STATUS_VALUES
        assert provider["name"]
        assert provider["last_checked"]
        assert "last_success" in provider
        assert provider["source_url"].startswith("https://")
        assert isinstance(provider["incidents"], list)

    assert _provider(snapshot, "modal")["status"] == "operational"
    assert _provider(snapshot, "upstash")["status"] == "operational"
    assert _provider(snapshot, "resend")["status"] == "operational"

    for key in ("dodo", "neon"):
        provider = _provider(snapshot, key)
        assert provider["status"] == "unknown"
        assert provider["detail"] == "feed_unavailable"
        assert provider["last_success"] is None
        assert provider["incidents"] == []


@respx.mock
async def test_statuspage_and_modal_incidents_are_parsed_and_sanitized() -> None:
    respx.get(UPSTASH_URL).mock(
        return_value=httpx.Response(
            200,
            json=_upstash_payload(
                indicator="minor",
                incidents=[
                    {
                        "name": "Elevated Redis latency\n",
                        "status": "investigating",
                        "shortlink": "https://stspg.io/abc123",
                        "updated_at": "2026-12-01T10:00:00Z",
                    },
                    {
                        "name": "Regional issue",
                        "status": "monitoring",
                        "url": "https://status.upstash.com/incidents/regional",
                        "updated_at": "2026-12-01T11:00:00Z",
                    },
                    {
                        "name": "Script injection",
                        "status": "identified",
                        "url": "javascript:alert(1)",
                        "updated_at": "not-a-timestamp",
                    },
                    {
                        "name": "Resolved incident",
                        "status": "resolved",
                        "url": "https://status.upstash.com/incidents/old",
                    },
                ],
            ),
        )
    )
    respx.get(RESEND_URL).mock(
        return_value=httpx.Response(
            200,
            json=_resend_payload(
                indicator="major",
                incidents=[
                    {
                        "name": "Email delivery outage",
                        "status": "monitoring",
                        "url": "https://resend-status.com/incidents/delivery",
                        "updated_at": "2026-12-01T12:00:00Z",
                    }
                ],
            ),
        )
    )
    respx.get(MODAL_URL).mock(
        return_value=httpx.Response(
            200,
            json=_modal_payload(
                aggregate_state="degraded",
                reports=[
                    {
                        "type": "status_report",
                        "attributes": {
                            "title": "Functions degraded",
                            "aggregate_state": "degraded",
                            "starts_at": "2026-12-01T09:00:00Z",
                        },
                    },
                    {
                        "type": "status_report",
                        "attributes": {
                            "title": "Old resolved report",
                            "aggregate_state": "resolved",
                            "starts_at": "2026-11-01T09:00:00Z",
                        },
                    },
                ],
            ),
        )
    )

    snapshot = await status_service.get_provider_statuses()

    upstash = _provider(snapshot, "upstash")
    assert upstash["status"] == "degraded"
    assert [incident["title"] for incident in upstash["incidents"]] == [
        "Elevated Redis latency",
        "Regional issue",
        "Script injection",
    ]
    assert upstash["incidents"][0]["url"] == "https://status.upstash.com/"
    assert upstash["incidents"][0]["updated_at"] == "2026-12-01T10:00:00+00:00"
    assert upstash["incidents"][1]["url"] == "https://status.upstash.com/incidents/regional"
    assert upstash["incidents"][2]["url"] == "https://status.upstash.com/"
    assert upstash["incidents"][2]["updated_at"] is None

    resend = _provider(snapshot, "resend")
    assert resend["status"] == "outage"
    assert resend["incidents"][0]["url"] == "https://resend-status.com/incidents/delivery"
    assert resend["incidents"][0]["status"] == "monitoring"

    modal = _provider(snapshot, "modal")
    assert modal["status"] == "degraded"
    assert [incident["title"] for incident in modal["incidents"]] == ["Functions degraded"]
    assert modal["incidents"][0]["url"] == "https://status.modal.com/"
    assert modal["incidents"][0]["updated_at"] == "2026-12-01T09:00:00+00:00"


@respx.mock
async def test_timeout_non_200_and_malformed_json_degrade_to_unknown() -> None:
    def _timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream timed out", request=request)

    respx.get(UPSTASH_URL).mock(side_effect=_timeout)
    respx.get(RESEND_URL).mock(return_value=httpx.Response(503, text="unavailable"))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, content=b"{not-json"))

    snapshot = await status_service.get_provider_statuses()

    for key in ("modal", "upstash", "resend"):
        provider = _provider(snapshot, key)
        assert provider["status"] == "unknown"
        assert provider["detail"] == "unavailable"
        assert provider["incidents"] == []
    for key in ("dodo", "neon"):
        assert _provider(snapshot, key)["detail"] == "feed_unavailable"


@respx.mock
async def test_structural_malformed_feeds_never_report_operational() -> None:
    respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, json={"unexpected": True}))
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json={"status": {"indicator": "weird"}}))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json={"data": {"attributes": {}}}))

    snapshot = await status_service.get_provider_statuses()
    for key in ("modal", "upstash", "resend"):
        assert _provider(snapshot, key)["status"] == "unknown"
        assert _provider(snapshot, key)["last_success"] is None


@respx.mock
async def test_oversized_feed_is_rejected() -> None:
    huge = json.dumps({"status": {"indicator": "none"}, "padding": "x" * (300 * 1024)})
    respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, content=huge.encode()))
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload()))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))

    snapshot = await status_service.get_provider_statuses()
    assert _provider(snapshot, "upstash")["status"] == "unknown"
    assert _provider(snapshot, "upstash")["detail"] == "unavailable"


@respx.mock
async def test_cache_hit_avoids_repeated_upstream_requests() -> None:
    upstash = respx.get(UPSTASH_URL).mock(
        return_value=httpx.Response(200, json=_upstash_payload())
    )
    resend = respx.get(RESEND_URL).mock(
        return_value=httpx.Response(200, json=_resend_payload())
    )
    modal = respx.get(MODAL_URL).mock(
        return_value=httpx.Response(200, json=_modal_payload())
    )

    first = await status_service.get_provider_statuses()
    second = await status_service.get_provider_statuses()

    assert first["cached"] is False
    assert second["cached"] is True
    assert upstash.call_count == 1
    assert resend.call_count == 1
    assert modal.call_count == 1


@respx.mock
async def test_redis_cache_snapshot_avoids_upstream_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import redis as redis_core

    class _FakeRedis:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        async def get(self, key: str) -> str | None:
            return self.values.get(key)

        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            self.values[key] = value

    fake = _FakeRedis()
    monkeypatch.setattr(redis_core, "redis_cache_client", fake)
    monkeypatch.setattr(redis_core.redis_manager, "redis_cache_client", fake)
    upstash = respx.get(UPSTASH_URL).mock(
        return_value=httpx.Response(200, json=_upstash_payload())
    )
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload()))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))

    first = await status_service.get_provider_statuses()
    assert first["cached"] is False
    assert status_service.REDIS_CACHE_KEY in fake.values

    status_service.reset_provider_status_cache()
    second = await status_service.get_provider_statuses()
    assert second["cached"] is True
    assert upstash.call_count == 1


@respx.mock
async def test_requests_are_public_unauthenticated_and_responses_have_no_secrets() -> None:
    upstash = respx.get(UPSTASH_URL).mock(
        return_value=httpx.Response(
            200,
            json=_upstash_payload(
                indicator="minor",
                incidents=[
                    {
                        "name": "Allowed link",
                        "status": "monitoring",
                        "url": "https://status.upstash.com/incidents/ok",
                    },
                    {
                        "name": "HTTP link",
                        "status": "monitoring",
                        "url": "http://status.upstash.com/incidents/plain",
                    },
                    {
                        "name": "Foreign host",
                        "status": "monitoring",
                        "url": "https://evil.example/collect",
                    },
                    {
                        "name": "Credentialed link",
                        "status": "monitoring",
                        "url": "https://user:pass@status.upstash.com/incidents/creds",
                    },
                ],
            ),
        )
    )
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload()))
    modal = respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))

    snapshot = await status_service.get_provider_statuses()
    serialized = json.dumps(snapshot)

    for route in (upstash, modal):
        request = route.calls.last.request
        header_names = {name.lower() for name in request.headers}
        assert "authorization" not in header_names
        assert "cookie" not in header_names
        assert "x-api-key" not in header_names
        assert "dodo-secret-sentinel" not in str(request.headers)
        assert "resend-secret-sentinel" not in str(request.headers)
    assert "dodo-secret-sentinel" not in serialized
    assert "resend-secret-sentinel" not in serialized

    upstash_result = _provider(snapshot, "upstash")
    assert all(
        incident["url"] == "https://status.upstash.com/incidents/ok"
        or incident["url"] == "https://status.upstash.com/"
        for incident in upstash_result["incidents"]
    )
    for incident in upstash_result["incidents"]:
        parsed = urlsplit(incident["url"])
        assert parsed.scheme == "https"
        assert parsed.hostname == "status.upstash.com"
        assert parsed.username is None and parsed.password is None


def test_env_override_requires_allowlisted_https_host(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = next(item for item in status_service.PROVIDERS if item["key"] == "dodo")

    for bad in (
        "http://status.dodopayments.com/feed.json",
        "https://evil.example/feed.json",
        "https://status.dodopayments.com.evil.example/feed.json",
        "https://user:pass@status.dodopayments.com/feed.json",
    ):
        monkeypatch.setenv("PROVIDER_STATUS_FEED_DODO", bad)
        assert status_service._resolve_feed_url(provider) is None

    monkeypatch.setenv("PROVIDER_STATUS_FEED_DODO", "https://status.dodopayments.com/feed.json")
    assert status_service._resolve_feed_url(provider) == "https://status.dodopayments.com/feed.json"


@respx.mock
async def test_configured_dodo_and_neon_feeds_parse_defensively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "PROVIDER_STATUS_FEED_DODO", "https://status.dodopayments.com/feed.json"
    )
    monkeypatch.setenv(
        "PROVIDER_STATUS_URL_NEON", "https://neonstatus.com/api/status.json"
    )
    respx.get("https://status.dodopayments.com/feed.json").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "degraded",
                "incidents": [
                    {
                        "title": "Payments delayed",
                        "url": "https://status.dodopayments.com/incidents/1",
                        "status": "investigating",
                        "updated_at": "2026-12-01T08:00:00Z",
                    }
                ],
            },
        )
    )
    respx.get("https://neonstatus.com/api/status.json").mock(
        return_value=httpx.Response(200, content=b"<html>not json</html>")
    )
    respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, json=_upstash_payload()))
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload()))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))

    snapshot = await status_service.get_provider_statuses()

    dodo = _provider(snapshot, "dodo")
    assert dodo["status"] == "degraded"
    assert dodo["last_success"] is not None
    assert dodo["incidents"][0]["title"] == "Payments delayed"
    assert dodo["incidents"][0]["url"] == "https://status.dodopayments.com/incidents/1"

    neon = _provider(snapshot, "neon")
    assert neon["status"] == "unknown"
    assert neon["detail"] == "feed_unavailable"


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
) -> tuple[str, str]:
    user_id = str(uuid.uuid4())
    email = f"test_provider_status_{user_id.replace('-', '')}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, :name, :role, true, 'free', 'active', false)"
        ),
        {
            "id": user_id,
            "email": email,
            "name": "Provider Status User",
            "role": role,
        },
    )
    await db.commit()
    return user_id, email


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"provider_status_sess_{uuid.uuid4().hex}"
    await db.execute(
        text('INSERT INTO session (id, "userId", "expiresAt", token) VALUES (:id, :uid, :exp, :tok)'),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(timezone.utc) + timedelta(days=1),
            "tok": token,
        },
    )
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


async def _headers(db: AsyncSession, role: str) -> dict[str, str]:
    user_id, _ = await _create_user(db, role=role)
    return await _session_headers(db, user_id)


async def test_provider_status_endpoint_requires_admin(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = {
        "generated_at": "2026-12-30T00:00:00+00:00",
        "cached": False,
        "providers": [
            {
                "key": key,
                "name": key.title(),
                "status": "operational" if key in {"upstash", "resend", "modal"} else "unknown",
                "last_checked": "2026-12-30T00:00:00+00:00",
                "last_success": None,
                "source_url": "https://status.example/",
                "incidents": [],
                **({"detail": "feed_unavailable"} if key in {"dodo", "neon"} else {}),
            }
            for key in PROVIDER_KEYS
        ],
    }

    async def _fake_snapshot() -> dict:
        return sample

    monkeypatch.setattr(status_service, "get_provider_statuses", _fake_snapshot)

    anonymous = await client.get("/admin/operations/providers")
    assert anonymous.status_code == 401

    support = await _headers(db_session, "support")
    forbidden = await client.get("/admin/operations/providers", headers=support)
    assert forbidden.status_code == 403

    admin = await _headers(db_session, "admin")
    allowed = await client.get("/admin/operations/providers", headers=admin)
    assert allowed.status_code == 200
    body = allowed.json()
    assert body == sample
    assert "dodo-secret-sentinel" not in allowed.text
    assert "resend-secret-sentinel" not in allowed.text
    assert "Authorization" not in body
