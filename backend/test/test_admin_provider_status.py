"""Admin provider status feeds: allowlisting, timeouts, caching and authz."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

import httpx
import pytest
import respx
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import provider_status_service as status_service

DODO_URL = "https://status.dodopayments.com/rss"
UPSTASH_URL = "https://status.upstash.com/api/v2/summary.json"
RESEND_URL = "https://resend-status.com/api/v2/summary.json"
MODAL_URL = "https://status.modal.com/index.json"
NEON_URL = "https://api.status.io/1.0/status/6878fc85709daa75be6c7e3c"

PROVIDER_KEYS = ["dodo", "modal", "neon", "upstash", "resend"]
STATUS_VALUES = {"operational", "degraded", "outage", "maintenance", "unknown"}


def _provider(snapshot: dict, key: str) -> dict:
    return next(provider for provider in snapshot["providers"] if provider["key"] == key)


def _upstash_payload(
    *,
    indicator: str = "none",
    incidents: list | None = None,
    scheduled_maintenances: list | None = None,
    components: list | None = None,
) -> dict:
    return {
        "page": {"name": "Upstash Status"},
        "status": {"indicator": indicator, "description": "Status"},
        "components": components or [{"name": "Redis Global", "status": "operational"}],
        "incidents": incidents or [],
        "scheduled_maintenances": scheduled_maintenances or [],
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


def _neon_payload(
    *,
    status: str | None = "Operational",
    status_code: int | None = 100,
    incidents: list | None = None,
    maintenance: dict | None = None,
) -> dict:
    overall: dict = {}
    if status is not None:
        overall["status"] = status
    if status_code is not None:
        overall["status_code"] = status_code
    return {
        "result": {
            "status_overall": overall,
            "status": [],
            "incidents": incidents or [],
            "maintenance": maintenance or {"active": [], "upcoming": []},
        }
    }


def _rss_item(
    *,
    title: str,
    link: str,
    pub_date: str,
    description: str = "",
    extra: str = "",
) -> str:
    return (
        "<item>"
        f"<title>{escape(title)}</title>"
        f"<description>{escape(description)}</description>"
        f"<link>{escape(link)}</link>"
        f"<guid>{escape(link)}</guid>"
        f"<pubDate>{escape(pub_date)}</pubDate>"
        f"{extra}"
        "</item>"
    )


def _dodo_rss(items: list[str] | None = None) -> bytes:
    channel = (
        '<rss version="2.0"><channel>'
        "<title>Dodo Payments Status Updates</title>"
        "<description>Current status of Dodo Payments services</description>"
        "<link>https://status.dodopayments.com</link>"
        f"{''.join(items or [])}"
        "</channel></rss>"
    )
    return channel.encode("utf-8")


def _mock_healthy_feeds(router: respx.MockRouter) -> dict[str, Any]:
    return {
        "dodo": router.get(DODO_URL).mock(return_value=httpx.Response(200, content=_dodo_rss())),
        "modal": router.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload())),
        "neon": router.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload())),
        "upstash": router.get(UPSTASH_URL).mock(return_value=httpx.Response(200, json=_upstash_payload())),
        "resend": router.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload())),
    }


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


def test_real_public_feeds_are_configured_for_all_providers() -> None:
    assert [provider["key"] for provider in status_service.PROVIDERS] == PROVIDER_KEYS
    for provider in status_service.PROVIDERS:
        feed_url = provider["feed_url"]
        assert isinstance(feed_url, str) and feed_url.startswith("https://")
        assert urlsplit(feed_url).hostname in provider["allowed_hosts"]
    dodo = next(item for item in status_service.PROVIDERS if item["key"] == "dodo")
    neon = next(item for item in status_service.PROVIDERS if item["key"] == "neon")
    assert dodo["feed_url"] == DODO_URL and dodo["adapter"] == "rss"
    assert neon["feed_url"] == NEON_URL and neon["adapter"] == "statusio"


async def test_all_providers_returned_with_real_feed_shapes() -> None:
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
        assert isinstance(provider["scheduled_maintenances"], list)

    assert _provider(snapshot, "modal")["status"] == "operational"
    assert _provider(snapshot, "neon")["status"] == "operational"
    assert _provider(snapshot, "upstash")["status"] == "operational"
    assert _provider(snapshot, "resend")["status"] == "operational"

    dodo = _provider(snapshot, "dodo")
    assert dodo["status"] == "unknown"
    assert dodo["detail"] == "status_not_reported"
    assert dodo["last_success"] is None
    assert dodo["incidents"] == []


@respx.mock
async def test_statuspage_and_modal_incidents_are_parsed_and_sanitized() -> None:
    respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=_dodo_rss()))
    respx.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload()))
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
async def test_neon_statusio_real_shape_and_status_codes() -> None:
    respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=_dodo_rss()))
    respx.get(NEON_URL).mock(
        return_value=httpx.Response(
            200,
            json=_neon_payload(
                status="Degraded Performance",
                status_code=300,
                incidents=[
                    {
                        "title": "Branch operations degraded",
                        "status": "Monitoring",
                        "url": "https://neonstatus.com/incidents/branch-1",
                        "updated_at": "2026-12-01T13:00:00Z",
                    }
                ],
                maintenance={
                    "active": [],
                    "upcoming": [
                        {
                            "title": "Planned control plane upgrade",
                            "status": "Scheduled",
                            "url": "https://neonstatus.com/maintenance/upcoming-1",
                            "scheduled_for": "2027-01-10T10:00:00Z",
                        }
                    ],
                },
            ),
        )
    )
    respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, json=_upstash_payload()))
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload()))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))

    snapshot = await status_service.get_provider_statuses()
    neon = _provider(snapshot, "neon")
    assert neon["status"] == "degraded"
    assert neon["last_success"] is not None
    assert neon["incidents"][0]["title"] == "Branch operations degraded"
    assert neon["incidents"][0]["status"] == "monitoring"
    assert neon["incidents"][0]["url"] == "https://neonstatus.com/incidents/branch-1"
    assert neon["scheduled_maintenances"][0]["title"] == "Planned control plane upgrade"
    assert neon["scheduled_maintenances"][0]["status"] == "scheduled"


def test_neon_statusio_maps_status_text_and_codes() -> None:
    provider = next(item for item in status_service.PROVIDERS if item["key"] == "neon")
    cases = [
        ({"status": "Operational", "status_code": 100}, "operational"),
        ({"status": "Planned Maintenance", "status_code": 200}, "maintenance"),
        ({"status": "Degraded Performance", "status_code": 300}, "degraded"),
        ({"status": "Partial Service Disruption", "status_code": 400}, "degraded"),
        ({"status": "Service Disruption", "status_code": 500}, "outage"),
        ({"status_code": 200}, "maintenance"),
        ({"status_code": 500}, "outage"),
        ({"status": "mystery", "status_code": 999}, None),
        ({"status_code": "100"}, "operational"),
    ]
    for overall, expected in cases:
        parsed = status_service._parse_statusio({"result": {"status_overall": overall, "incidents": []}}, provider)
        if expected is None:
            assert parsed is None
        else:
            assert parsed is not None
            assert parsed[0] == expected, overall


@respx.mock
async def test_dodo_rss_parses_incidents_and_future_maintenance_without_inferring_status() -> None:
    future = datetime.now(timezone.utc) + timedelta(days=2)
    future_rfc = format_datetime(future, usegmt=True)
    rss = _dodo_rss(
        [
            _rss_item(
                title="Incident: Checkout is offline",
                description="Checkout is not responding as expected.",
                link="https://status.dodopayments.com/incidents/checkout-1",
                pub_date="Thu, 03 Dec 2026 09:36:28 GMT",
            ),
            _rss_item(
                title="Scheduled Maintenance: Database upgrade",
                description="Scheduled from next week.",
                link="https://status.dodopayments.com/scheduled-events/db-upgrade",
                pub_date=future_rfc,
            ),
            _rss_item(
                title="Scheduled Maintenance: Old maintenance",
                description="Completed last year.",
                link="https://status.dodopayments.com/scheduled-events/old",
                pub_date="Mon, 01 Jan 2024 09:00:00 GMT",
            ),
        ]
    )
    respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=rss))
    respx.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload()))
    respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, json=_upstash_payload()))
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload()))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))

    snapshot = await status_service.get_provider_statuses()
    dodo = _provider(snapshot, "dodo")
    # The RSS feed has no current-status field; never infer operational.
    assert dodo["status"] == "unknown"
    assert dodo["detail"] == "status_not_reported"
    assert dodo["last_success"] is None
    assert [incident["title"] for incident in dodo["incidents"]] == ["Incident: Checkout is offline"]
    assert dodo["incidents"][0]["url"] == "https://status.dodopayments.com/incidents/checkout-1"
    assert dodo["incidents"][0]["status"] == "reported"
    assert dodo["incidents"][0]["updated_at"] == "2026-12-03T09:36:28+00:00"
    assert [item["title"] for item in dodo["scheduled_maintenances"]] == ["Scheduled Maintenance: Database upgrade"]
    assert dodo["scheduled_maintenances"][0]["status"] == "scheduled"
    assert dodo["scheduled_maintenances"][0]["url"] == "https://status.dodopayments.com/scheduled-events/db-upgrade"
    assert dodo["scheduled_maintenances"][0]["updated_at"] == future.replace(microsecond=0).isoformat()


@respx.mock
async def test_dodo_empty_or_old_rss_never_infers_operational() -> None:
    rss = _dodo_rss(
        [
            _rss_item(
                title="Scheduled Maintenance: Old maintenance",
                link="https://status.dodopayments.com/scheduled-events/old",
                pub_date="Mon, 01 Jan 2024 09:00:00 GMT",
            )
        ]
    )
    respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=rss))
    respx.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload()))
    respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, json=_upstash_payload()))
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload()))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))

    snapshot = await status_service.get_provider_statuses()
    dodo = _provider(snapshot, "dodo")
    assert dodo["status"] == "unknown"
    assert dodo["detail"] == "status_not_reported"
    assert dodo["incidents"] == []
    assert dodo["scheduled_maintenances"] == []


@respx.mock
async def test_dodo_rss_rejects_dtd_and_entity_declarations() -> None:
    malicious = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b'<rss version="2.0"><channel><item>'
        b"<title>&xxe;</title>"
        b"<link>https://status.dodopayments.com/incidents/1</link>"
        b"<pubDate>Thu, 03 Dec 2026 09:36:28 GMT</pubDate>"
        b"</item></channel></rss>"
    )
    respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=malicious))
    respx.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload()))
    respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, json=_upstash_payload()))
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload()))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))

    snapshot = await status_service.get_provider_statuses()
    dodo = _provider(snapshot, "dodo")
    assert dodo["status"] == "unknown"
    assert dodo["detail"] == "unavailable"
    assert dodo["incidents"] == []


@respx.mock
async def test_future_scheduled_maintenance_is_separate_and_does_not_change_status() -> None:
    respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=_dodo_rss()))
    respx.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload()))
    respx.get(UPSTASH_URL).mock(
        return_value=httpx.Response(
            200,
            json=_upstash_payload(
                indicator="none",
                incidents=[
                    {
                        "name": "Active incident",
                        "status": "investigating",
                        "url": "https://status.upstash.com/incidents/active",
                    }
                ],
                scheduled_maintenances=[
                    {
                        "name": "Database upgrade window",
                        "status": "scheduled",
                        "scheduled_for": "2027-01-05T10:00:00Z",
                        "url": "https://status.upstash.com/maintenance/db-upgrade",
                    },
                    {
                        "name": "Completed maintenance",
                        "status": "completed",
                        "scheduled_for": "2026-12-01T10:00:00Z",
                        "url": "https://status.upstash.com/maintenance/old",
                    },
                ],
            ),
        )
    )
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload()))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))

    snapshot = await status_service.get_provider_statuses()
    upstash = _provider(snapshot, "upstash")
    assert upstash["status"] == "operational"
    assert [incident["title"] for incident in upstash["incidents"]] == ["Active incident"]
    assert [item["title"] for item in upstash["scheduled_maintenances"]] == ["Database upgrade window"]
    assert upstash["scheduled_maintenances"][0]["status"] == "scheduled"
    assert upstash["scheduled_maintenances"][0]["url"] == ("https://status.upstash.com/maintenance/db-upgrade")


@respx.mock
async def test_timeout_non_200_and_malformed_json_degrade_to_unknown() -> None:
    def _timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream timed out", request=request)

    respx.get(DODO_URL).mock(return_value=httpx.Response(503, text="unavailable"))
    respx.get(UPSTASH_URL).mock(side_effect=_timeout)
    respx.get(RESEND_URL).mock(return_value=httpx.Response(503, text="unavailable"))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, content=b"{not-json"))
    respx.get(NEON_URL).mock(return_value=httpx.Response(200, content=b"<html>not json</html>"))

    snapshot = await status_service.get_provider_statuses()

    for key in PROVIDER_KEYS:
        provider = _provider(snapshot, key)
        assert provider["status"] == "unknown"
        assert provider["detail"] == "unavailable"
        assert provider["incidents"] == []
        assert provider["last_success"] is None


@respx.mock
async def test_structural_malformed_feeds_never_report_operational() -> None:
    respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=b"<html>not xml</html>"))
    respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, json={"unexpected": True}))
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json={"status": {"indicator": "weird"}}))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json={"data": {"attributes": {}}}))
    respx.get(NEON_URL).mock(return_value=httpx.Response(200, json={"result": {"status_overall": {}}}))

    snapshot = await status_service.get_provider_statuses()
    for key in PROVIDER_KEYS:
        assert _provider(snapshot, key)["status"] == "unknown"
        assert _provider(snapshot, key)["last_success"] is None


@respx.mock
async def test_oversized_feed_is_rejected() -> None:
    huge = json.dumps({"status": {"indicator": "none"}, "padding": "x" * (300 * 1024)})
    respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=_dodo_rss()))
    respx.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload()))
    respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, content=huge.encode()))
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload()))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))

    snapshot = await status_service.get_provider_statuses()
    assert _provider(snapshot, "upstash")["status"] == "unknown"
    assert _provider(snapshot, "upstash")["detail"] == "unavailable"


@respx.mock
async def test_pathological_date_deep_json_and_lone_surrogate_are_isolated() -> None:
    respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=_dodo_rss()))
    respx.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload()))
    respx.get(UPSTASH_URL).mock(
        return_value=httpx.Response(
            200,
            json=_upstash_payload(
                indicator="none",
                incidents=[
                    {
                        "name": "Bad timestamp incident",
                        "status": "monitoring",
                        "url": "https://status.upstash.com/incidents/date",
                        "updated_at": "0001-01-01T00:00:00+05:00",
                    }
                ],
            ),
        )
    )
    depth = 2000
    deeply_nested = (b'{"a":' * depth) + b"1" + (b"}" * depth)
    assert len(deeply_nested) < status_service.MAX_FEED_BYTES
    resend = respx.get(RESEND_URL).mock(return_value=httpx.Response(200, content=deeply_nested))
    modal = respx.get(MODAL_URL).mock(
        return_value=httpx.Response(
            200,
            content=(
                b'{"data":{"attributes":{"aggregate_state":"degraded"}},'
                b'"included":[{"type":"status_report","attributes":'
                b'{"title":"Lone surrogate link","aggregate_state":"monitoring",'
                b'"url":"https://status.modal.com/incidents/\\ud800"}}]}'
            ),
        )
    )

    snapshot = await status_service.get_provider_statuses()
    serialized = json.dumps(snapshot)

    upstash = _provider(snapshot, "upstash")
    assert upstash["status"] == "operational"
    assert upstash["incidents"][0]["updated_at"] is None
    assert upstash["last_success"] is not None

    resend_result = _provider(snapshot, "resend")
    assert resend_result["status"] == "unknown"
    assert resend_result["detail"] == "unavailable"
    assert resend_result["last_success"] is None

    modal_result = _provider(snapshot, "modal")
    assert modal_result["status"] == "degraded"
    assert modal_result["incidents"][0]["title"] == "Lone surrogate link"
    assert modal_result["incidents"][0]["url"] == "https://status.modal.com/"
    assert "\\ud800" not in serialized.lower()

    # Cache behavior stays intact after isolated failures.
    with respx.mock(assert_all_called=False) as router:
        respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=_dodo_rss()))
        respx.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload()))
        respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, json=_upstash_payload()))
        respx.get(RESEND_URL).mock(return_value=httpx.Response(503))
        respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))
        second = await status_service.get_provider_statuses()

    assert second["cached"] is True
    assert resend.call_count == 1
    assert modal.call_count == 1
    assert _provider(second, "modal")["status"] == "degraded"


@respx.mock
async def test_trickling_body_hits_overall_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    class _TrickleResponse:
        status_code = 200
        headers: dict[str, str] = {}

        async def aiter_bytes(self):
            yield b'{"status":'
            await asyncio.sleep(0.4)
            yield b'{"indicator":"none"}}'

    class _StreamContext:
        async def __aenter__(self):
            return _TrickleResponse()

        async def __aexit__(self, *args):
            return False

    class _TrickleClient:
        def stream(self, method: str, url: str):
            return _StreamContext()

    monkeypatch.setattr(status_service, "FEED_TIMEOUT_SECONDS", 0.05)
    provider = next(item for item in status_service.PROVIDERS if item["key"] == "modal")
    started = time.monotonic()
    body = await status_service._fetch_body(_TrickleClient(), provider["feed_url"], provider_key=provider["key"])
    elapsed = time.monotonic() - started
    assert body is None
    assert elapsed < 0.3

    started = time.monotonic()
    result = await status_service._check_provider(_TrickleClient(), provider, provider["feed_url"])
    elapsed = time.monotonic() - started
    assert result["status"] == "unknown"
    assert result["detail"] == "unavailable"
    assert elapsed < 0.3


@respx.mock
async def test_concurrent_cold_cache_misses_fetch_upstream_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routes = {
        "dodo": respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=_dodo_rss())),
        "modal": respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload())),
        "neon": respx.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload())),
        "upstash": respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, json=_upstash_payload())),
        "resend": respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload())),
    }
    real_build = status_service._build_snapshot
    build_calls = 0

    async def delayed_build() -> dict:
        nonlocal build_calls
        build_calls += 1
        await asyncio.sleep(0.05)
        return await real_build()

    monkeypatch.setattr(status_service, "_build_snapshot", delayed_build)

    snapshots = await asyncio.gather(*(status_service.get_provider_statuses() for _ in range(6)))

    assert build_calls == 1
    assert all(len(snapshot["providers"]) == len(PROVIDER_KEYS) for snapshot in snapshots)
    assert sum(1 for snapshot in snapshots if snapshot["cached"] is False) == 1
    assert all(route.call_count == 1 for route in routes.values())


@respx.mock
async def test_cache_hit_avoids_repeated_upstream_requests() -> None:
    routes = _mock_healthy_feeds(respx.mock)
    first = await status_service.get_provider_statuses()
    second = await status_service.get_provider_statuses()

    assert first["cached"] is False
    assert second["cached"] is True
    assert all(route.call_count == 1 for route in routes.values())


class _FakeClock:
    def __init__(self, *, monotonic: float = 1000.0) -> None:
        self.monotonic = monotonic
        self.utc = datetime(2027, 1, 1, tzinfo=timezone.utc)

    def advance(self, seconds: float) -> None:
        self.monotonic += seconds
        self.utc += timedelta(seconds=seconds)


def _install_clock(monkeypatch: pytest.MonkeyPatch, clock: _FakeClock) -> None:
    monkeypatch.setattr(status_service, "_monotonic", lambda: clock.monotonic)
    monkeypatch.setattr(status_service, "_utcnow", lambda: clock.utc)


class _FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.expiries: dict[str, int | None] = {}
        self.get_calls: list[str] = []

    async def get(self, key: str) -> str | None:
        self.get_calls.append(key)
        return self.values.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.values[key] = value
        self.expiries[key] = ex


@respx.mock
async def test_redis_cache_snapshot_avoids_upstream_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import redis as redis_core

    fake = _FakeRedis()
    monkeypatch.setattr(redis_core, "redis_cache_client", fake)
    monkeypatch.setattr(redis_core.redis_manager, "redis_cache_client", fake)
    routes = _mock_healthy_feeds(respx.mock)

    first = await status_service.get_provider_statuses()
    assert first["cached"] is False
    assert status_service.REDIS_CACHE_KEY in fake.values
    assert fake.expiries[status_service.REDIS_CACHE_KEY] == status_service.CACHE_TTL_SECONDS
    assert status_service.REDIS_LAST_SUCCESS_KEY in fake.values
    assert fake.expiries[status_service.REDIS_LAST_SUCCESS_KEY] == status_service.LAST_SUCCESS_TTL_SECONDS
    assert status_service.LAST_SUCCESS_TTL_SECONDS > status_service.CACHE_TTL_SECONDS

    status_service.reset_provider_status_cache()
    second = await status_service.get_provider_statuses()
    assert second["cached"] is True
    assert all(route.call_count == 1 for route in routes.values())


@respx.mock
async def test_stale_cache_returns_immediately_and_coalesces_background_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock()
    _install_clock(monkeypatch, clock)
    routes = _mock_healthy_feeds(respx.mock)
    first = await status_service.get_provider_statuses()
    assert first["cached"] is False

    clock.advance(status_service.CACHE_TTL_SECONDS + 5)
    started = asyncio.Event()
    gate = asyncio.Event()
    real_build = status_service._build_snapshot
    build_calls = 0

    async def gated_build() -> dict:
        nonlocal build_calls
        build_calls += 1
        started.set()
        await gate.wait()
        return await real_build()

    monkeypatch.setattr(status_service, "_build_snapshot", gated_build)

    stale_first = await status_service.get_provider_statuses()
    stale_second = await status_service.get_provider_statuses()
    task = status_service._refresh_task

    assert stale_first["cached"] is True
    assert stale_first["generated_at"] == first["generated_at"]
    assert stale_second["cached"] is True
    assert stale_second["generated_at"] == first["generated_at"]
    assert task is not None
    assert status_service._refresh_task is task

    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert build_calls == 1
    assert all(route.call_count == 1 for route in routes.values())

    gate.set()
    await asyncio.wait_for(task, timeout=1.0)
    assert status_service._refresh_task is None

    refreshed = await status_service.get_provider_statuses()
    assert refreshed["cached"] is True
    assert refreshed["generated_at"] != first["generated_at"]
    assert build_calls == 1
    assert all(route.call_count == 2 for route in routes.values())


@respx.mock
async def test_stale_cache_beyond_max_age_refreshes_synchronously(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock()
    _install_clock(monkeypatch, clock)
    routes = _mock_healthy_feeds(respx.mock)
    first = await status_service.get_provider_statuses()

    real_build = status_service._build_snapshot
    build_calls = 0

    async def counting_build() -> dict:
        nonlocal build_calls
        build_calls += 1
        return await real_build()

    monkeypatch.setattr(status_service, "_build_snapshot", counting_build)
    clock.advance(status_service.STALE_TTL_SECONDS)

    refreshed = await status_service.get_provider_statuses()

    assert refreshed["cached"] is False
    assert refreshed["generated_at"] != first["generated_at"]
    assert build_calls == 1
    assert status_service._refresh_task is None
    assert all(route.call_count == 2 for route in routes.values())


@respx.mock
async def test_background_refresh_failure_retains_stale_cache(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = _FakeClock()
    _install_clock(monkeypatch, clock)
    routes = _mock_healthy_feeds(respx.mock)
    first = await status_service.get_provider_statuses()
    success = _provider(first, "upstash")["last_success"]
    assert success is not None

    clock.advance(status_service.CACHE_TTL_SECONDS + 1)
    real_build = status_service._build_snapshot

    async def failing_build() -> dict:
        raise RuntimeError("refresh-secret-sentinel")

    monkeypatch.setattr(status_service, "_build_snapshot", failing_build)

    stale = await status_service.get_provider_statuses()
    assert stale["cached"] is True
    assert stale["generated_at"] == first["generated_at"]
    task = status_service._refresh_task
    assert task is not None

    with caplog.at_level(logging.WARNING, logger=status_service.logger.name):
        with pytest.raises(RuntimeError):
            await task

    assert status_service._refresh_task is None
    assert status_service._cache is not None
    assert status_service._cache[1]["generated_at"] == first["generated_at"]
    assert status_service._last_success["upstash"] == success
    assert any(getattr(record, "error_type", None) == "RuntimeError" for record in caplog.records)
    assert "refresh-secret-sentinel" not in caplog.text

    monkeypatch.setattr(status_service, "_build_snapshot", real_build)
    recovered_stale = await status_service.get_provider_statuses()
    assert recovered_stale["generated_at"] == first["generated_at"]
    recovery_task = status_service._refresh_task
    assert recovery_task is not None
    await asyncio.wait_for(recovery_task, timeout=1.0)

    refreshed = await status_service.get_provider_statuses()
    assert refreshed["cached"] is True
    assert refreshed["generated_at"] != first["generated_at"]
    assert _provider(refreshed, "upstash")["status"] == "operational"
    assert all(route.call_count == 2 for route in routes.values())


@respx.mock
async def test_background_refresh_provider_failure_keeps_last_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock()
    _install_clock(monkeypatch, clock)
    routes = _mock_healthy_feeds(respx.mock)
    first = await status_service.get_provider_statuses()
    success = _provider(first, "upstash")["last_success"]
    assert success is not None

    clock.advance(status_service.CACHE_TTL_SECONDS + 1)
    routes["upstash"].mock(return_value=httpx.Response(503, text="upstream down"))

    stale = await status_service.get_provider_statuses()
    assert stale["generated_at"] == first["generated_at"]
    task = status_service._refresh_task
    assert task is not None
    await asyncio.wait_for(task, timeout=1.0)

    refreshed = await status_service.get_provider_statuses()
    assert refreshed["cached"] is True
    assert refreshed["generated_at"] != first["generated_at"]
    upstash = _provider(refreshed, "upstash")
    assert upstash["status"] == "unknown"
    assert upstash["detail"] == "unavailable"
    assert upstash["last_success"] == success
    assert _provider(refreshed, "neon")["status"] == "operational"


@respx.mock
async def test_shutdown_cancels_background_refresh_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock()
    _install_clock(monkeypatch, clock)
    _mock_healthy_feeds(respx.mock)
    first = await status_service.get_provider_statuses()

    clock.advance(status_service.CACHE_TTL_SECONDS + 1)
    started = asyncio.Event()
    cancelled = False

    async def blocked_build() -> dict:
        nonlocal cancelled
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled = True
            raise

    monkeypatch.setattr(status_service, "_build_snapshot", blocked_build)
    stale = await status_service.get_provider_statuses()
    assert stale["generated_at"] == first["generated_at"]
    await asyncio.wait_for(started.wait(), timeout=1.0)
    task = status_service._refresh_task
    assert task is not None
    assert not task.done()

    await status_service.shutdown_provider_status_refresh()

    assert cancelled is True
    assert task.done()
    assert task.cancelled()
    assert status_service._refresh_task is None


@respx.mock
async def test_background_refresh_uses_public_headers_without_captured_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _FakeClock()
    _install_clock(monkeypatch, clock)
    routes = _mock_healthy_feeds(respx.mock)
    first = await status_service.get_provider_statuses()

    clock.advance(status_service.CACHE_TTL_SECONDS + 1)
    request_secret = contextvars.ContextVar("provider_status_request_secret", default=None)
    real_build = status_service._build_snapshot
    observed_context: list[Any] = []

    async def checking_build() -> dict:
        observed_context.append(request_secret.get())
        return await real_build()

    monkeypatch.setattr(status_service, "_build_snapshot", checking_build)
    token = request_secret.set("request-secret-sentinel")
    try:
        stale = await status_service.get_provider_statuses()
        assert stale["generated_at"] == first["generated_at"]
        task = status_service._refresh_task
        assert task is not None
        await asyncio.wait_for(task, timeout=1.0)
    finally:
        request_secret.reset(token)

    assert observed_context == [None]
    assert request_secret.get() is None
    for route in routes.values():
        assert route.call_count == 2
        request = route.calls.last.request
        header_names = {name.lower() for name in request.headers}
        assert "authorization" not in header_names
        assert "cookie" not in header_names
        assert "x-api-key" not in header_names
        rendered_headers = str(request.headers)
        assert "request-secret-sentinel" not in rendered_headers
        assert "dodo-secret-sentinel" not in rendered_headers
        assert "resend-secret-sentinel" not in rendered_headers
        assert request.headers["user-agent"] == status_service.USER_AGENT
        assert request.headers["accept"] == status_service.PUBLIC_FEED_HEADERS["Accept"]


@respx.mock
async def test_redis_snapshot_populates_local_cache_without_repeat_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import redis as redis_core

    clock = _FakeClock()
    _install_clock(monkeypatch, clock)
    fake = _FakeRedis()
    monkeypatch.setattr(redis_core, "redis_cache_client", fake)
    monkeypatch.setattr(redis_core.redis_manager, "redis_cache_client", fake)
    routes = _mock_healthy_feeds(respx.mock)

    first = await status_service.get_provider_statuses()
    assert first["cached"] is False
    generated_at = first["generated_at"]
    status_service.reset_provider_status_cache()
    fake.get_calls.clear()

    second = await status_service.get_provider_statuses()
    assert second["cached"] is True
    assert second["generated_at"] == generated_at
    assert fake.get_calls == [status_service.REDIS_CACHE_KEY]
    assert all(route.call_count == 1 for route in routes.values())

    fake.get_calls.clear()
    third = await status_service.get_provider_statuses()
    assert third["cached"] is True
    assert third["generated_at"] == generated_at
    assert fake.get_calls == []
    assert all(route.call_count == 1 for route in routes.values())

    clock.advance(status_service.CACHE_TTL_SECONDS + 1)
    fake.get_calls.clear()
    stale = await status_service.get_provider_statuses()
    assert stale["cached"] is True
    assert stale["generated_at"] == generated_at
    assert fake.get_calls == []
    assert all(route.call_count == 1 for route in routes.values())
    await status_service.shutdown_provider_status_refresh()


@respx.mock
async def test_stale_redis_snapshot_is_not_treated_as_fresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import redis as redis_core

    clock = _FakeClock()
    _install_clock(monkeypatch, clock)
    fake = _FakeRedis()
    monkeypatch.setattr(redis_core, "redis_cache_client", fake)
    monkeypatch.setattr(redis_core.redis_manager, "redis_cache_client", fake)
    routes = _mock_healthy_feeds(respx.mock)

    first = await status_service.get_provider_statuses()
    status_service.reset_provider_status_cache()
    clock.advance(status_service.CACHE_TTL_SECONDS + 1)

    refreshed = await status_service.get_provider_statuses()

    assert refreshed["cached"] is False
    assert refreshed["generated_at"] != first["generated_at"]
    assert all(route.call_count == 2 for route in routes.values())


@respx.mock
async def test_last_success_persists_in_redis_across_memory_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import redis as redis_core

    fake = _FakeRedis()
    monkeypatch.setattr(redis_core, "redis_cache_client", fake)
    monkeypatch.setattr(redis_core.redis_manager, "redis_cache_client", fake)
    respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=_dodo_rss()))
    respx.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload()))
    upstash = respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, json=_upstash_payload()))
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload()))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))

    first = await status_service.get_provider_statuses()
    success = _provider(first, "upstash")["last_success"]
    assert success is not None
    stored = json.loads(fake.values[status_service.REDIS_LAST_SUCCESS_KEY])
    assert stored["upstash"] == success
    assert stored["neon"] is not None
    assert "dodo" not in stored

    # Simulate a new process: in-memory state gone and the short snapshot
    # expired, while the longer last-success key remains.
    status_service.reset_provider_status_cache()
    fake.values.pop(status_service.REDIS_CACHE_KEY, None)
    upstash.mock(return_value=httpx.Response(503, text="upstream down"))

    second = await status_service.get_provider_statuses()
    failed = _provider(second, "upstash")
    assert failed["status"] == "unknown"
    assert failed["detail"] == "unavailable"
    assert failed["last_success"] == success
    assert _provider(second, "neon")["status"] == "operational"


@respx.mock
async def test_redis_unavailable_degrades_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import redis as redis_core

    class _BrokenRedis:
        async def get(self, key: str) -> str | None:
            raise ConnectionError("redis down")

        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            raise ConnectionError("redis down")

    broken = _BrokenRedis()
    monkeypatch.setattr(redis_core, "redis_cache_client", broken)
    monkeypatch.setattr(redis_core.redis_manager, "redis_cache_client", broken)
    routes = _mock_healthy_feeds(respx.mock)

    first = await status_service.get_provider_statuses()
    assert first["cached"] is False
    assert _provider(first, "upstash")["status"] == "operational"
    assert _provider(first, "neon")["status"] == "operational"
    second = await status_service.get_provider_statuses()
    assert second["cached"] is True
    assert all(route.call_count == 1 for route in routes.values())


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
    dodo = respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=_dodo_rss()))
    neon = respx.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload()))

    snapshot = await status_service.get_provider_statuses()
    serialized = json.dumps(snapshot)

    for route in (upstash, modal, dodo, neon):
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
        incident["url"] == "https://status.upstash.com/incidents/ok" or incident["url"] == "https://status.upstash.com/"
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

    assert status_service._validate_public_url("https://status.dodopayments.com/feed\nx", provider) is None
    assert status_service._validate_public_url("https://status.dodopayments.com/\ud800", provider) is None

    monkeypatch.setenv("PROVIDER_STATUS_FEED_DODO", "https://status.dodopayments.com/feed.json")
    assert status_service._resolve_feed_url(provider) == "https://status.dodopayments.com/feed.json"


@respx.mock
async def test_configured_dodo_and_neon_feeds_parse_defensively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROVIDER_STATUS_FEED_DODO", "https://status.dodopayments.com/feed.rss")
    monkeypatch.setenv("PROVIDER_STATUS_URL_NEON", "https://api.status.io/1.0/status/custom")
    rss = _dodo_rss(
        [
            _rss_item(
                title="Incident: Payments delayed",
                link="https://status.dodopayments.com/incidents/1",
                pub_date="Tue, 01 Dec 2026 08:00:00 GMT",
            )
        ]
    )
    respx.get("https://status.dodopayments.com/feed.rss").mock(return_value=httpx.Response(200, content=rss))
    respx.get("https://api.status.io/1.0/status/custom").mock(
        return_value=httpx.Response(200, content=b"<html>not json</html>")
    )
    respx.get(UPSTASH_URL).mock(return_value=httpx.Response(200, json=_upstash_payload()))
    respx.get(RESEND_URL).mock(return_value=httpx.Response(200, json=_resend_payload()))
    respx.get(MODAL_URL).mock(return_value=httpx.Response(200, json=_modal_payload()))

    snapshot = await status_service.get_provider_statuses()

    dodo = _provider(snapshot, "dodo")
    assert dodo["status"] == "unknown"
    assert dodo["detail"] == "status_not_reported"
    assert dodo["last_success"] is None
    assert dodo["incidents"][0]["title"] == "Incident: Payments delayed"
    assert dodo["incidents"][0]["url"] == "https://status.dodopayments.com/incidents/1"

    neon = _provider(snapshot, "neon")
    assert neon["status"] == "unknown"
    assert neon["detail"] == "unavailable"


@respx.mock
async def test_provider_status_endpoint_isolates_crashing_feed_and_caches(
    test_application,
) -> None:
    from app.middleware.auth_middleware import require_admin_actor

    async def _admin_actor() -> dict:
        return {"id": "admin", "email": "admin@example.com", "role": "admin"}

    test_application.dependency_overrides[require_admin_actor] = _admin_actor
    depth = 2000
    deeply_nested = (b'{"a":' * depth) + b"1" + (b"}" * depth)
    respx.get(DODO_URL).mock(return_value=httpx.Response(200, content=_dodo_rss()))
    respx.get(NEON_URL).mock(return_value=httpx.Response(200, json=_neon_payload()))
    respx.get(UPSTASH_URL).mock(
        return_value=httpx.Response(
            200,
            json=_upstash_payload(
                incidents=[
                    {
                        "name": "Bad timestamp",
                        "status": "monitoring",
                        "url": "https://status.upstash.com/incidents/date",
                        "updated_at": "0001-01-01T00:00:00+05:00",
                    }
                ]
            ),
        )
    )
    resend = respx.get(RESEND_URL).mock(return_value=httpx.Response(200, content=deeply_nested))
    modal = respx.get(MODAL_URL).mock(
        return_value=httpx.Response(
            200,
            content=(
                b'{"data":{"attributes":{"aggregate_state":"degraded"}},'
                b'"included":[{"type":"status_report","attributes":'
                b'{"title":"Lone surrogate link","aggregate_state":"monitoring",'
                b'"url":"https://status.modal.com/incidents/\\ud800"}}]}'
            ),
        )
    )
    try:
        transport = ASGITransport(app=test_application)
        async with AsyncClient(transport=transport, base_url="http://localhost") as ac:
            first = await ac.get("/admin/operations/providers")
            assert first.status_code == 200
            body = first.json()
            assert [provider["key"] for provider in body["providers"]] == PROVIDER_KEYS
            assert _provider(body, "resend")["status"] == "unknown"
            assert _provider(body, "resend")["detail"] == "unavailable"
            assert _provider(body, "dodo")["status"] == "unknown"
            assert _provider(body, "dodo")["detail"] == "status_not_reported"
            assert _provider(body, "neon")["status"] == "operational"
            assert _provider(body, "upstash")["status"] == "operational"
            assert _provider(body, "upstash")["incidents"][0]["updated_at"] is None
            assert _provider(body, "modal")["status"] == "degraded"
            assert _provider(body, "modal")["incidents"][0]["url"] == "https://status.modal.com/"
            assert "\\ud800" not in first.text.lower()

            second = await ac.get("/admin/operations/providers")
            assert second.status_code == 200
            assert second.json()["cached"] is True
    finally:
        test_application.dependency_overrides.pop(require_admin_actor, None)

    assert resend.call_count == 1
    assert modal.call_count == 1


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
                "status": "operational" if key in {"neon", "upstash", "resend", "modal"} else "unknown",
                "last_checked": "2026-12-30T00:00:00+00:00",
                "last_success": None,
                "source_url": "https://status.example/",
                "incidents": [],
                "scheduled_maintenances": [],
                **({"detail": "status_not_reported"} if key == "dodo" else {}),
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
