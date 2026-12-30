"""Native admin PostHog dashboards (#2171) regressions.

No live PostHog request is made. Covers bounded allowlist parsing, admin auth,
SSRF/host restrictions, upstream failures, projection/redaction, audit and the
no-public-share-token/no-iframe boundary.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import admin_posthog_controls_routes as routes
from app.core.config import settings
from app.database.connection import get_db
from app.middleware.auth_middleware import require_admin_actor
from app.services import posthog_admin_service as posthog
from app.services import posthog_embed_service as embeds
from app.services.admin_audit_service import AdminActor

SECRET = "test-embed-personal-key-placeholder"
VALID_DASHBOARDS = json.dumps(
    [
        {
            "key": "activation",
            "dashboard_id": "12345",
            "label": "Activation overview",
            "description": "Aggregate onboarding funnel",
        }
    ]
)


class _FakeResponse:
    def __init__(self, status_code: int = 200, payload: Any = None, body: str | None = None):
        self.status_code = status_code
        if body is not None:
            self._body = body.encode("utf-8")
        else:
            self._body = json.dumps(payload if payload is not None else {}).encode("utf-8")

    async def aiter_bytes(self):
        yield self._body


class _FakeStream:
    def __init__(self, response: _FakeResponse):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *exc_info):
        return False


class _FakeHttp:
    calls: list[dict[str, Any]] = []
    responses: list[_FakeResponse] = []
    on_stream = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    def stream(self, method, url, **kwargs):
        if self.__class__.on_stream is not None:
            self.__class__.on_stream()
        self.__class__.calls.append(
            {"method": method, "url": url, "headers": kwargs.get("headers"), "params": kwargs.get("params")}
        )
        return _FakeStream(self.__class__.responses.pop(0))


class _FakeDb:
    def __init__(self):
        self.added: list[Any] = []
        self.commits = 0
        self.rollbacks = 0

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def refresh(self, item):
        return None


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", SECRET)
    monkeypatch.setattr(settings, "POSTHOG_PROJECT_ID", "756020")
    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "https://us.posthog.com")
    monkeypatch.setattr(settings, "POSTHOG_HOST", "https://us.i.posthog.com")
    monkeypatch.setattr(settings, "POSTHOG_QUERY_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(settings, "POSTHOG_QUERY_MAX_RESPONSE_BYTES", 64 * 1024)
    monkeypatch.setattr(settings, "POSTHOG_EMBED_ENABLED", True)
    monkeypatch.setattr(settings, "POSTHOG_EMBED_DASHBOARDS", VALID_DASHBOARDS)
    _FakeHttp.calls = []
    _FakeHttp.responses = []
    _FakeHttp.on_stream = None
    monkeypatch.setattr(posthog.httpx, "AsyncClient", _FakeHttp)
    return monkeypatch


def _app(fake_db: _FakeDb, actor: AdminActor | None = None):
    app = FastAPI()
    app.include_router(routes.admin_router)
    app.include_router(routes.router)

    async def override_db():
        yield fake_db

    app.dependency_overrides[get_db] = override_db
    if actor is not None:
        async def override_admin():
            return actor

        app.dependency_overrides[require_admin_actor] = override_admin
    return app


def test_embed_allowlist_parses_strict_bounded_entries():
    entries = embeds.parse_embed_allowlist(VALID_DASHBOARDS)
    assert len(entries) == 1
    assert entries[0].key == "activation"
    assert entries[0].dashboard_id == "12345"
    assert entries[0].description == "Aggregate onboarding funnel"
    assert embeds.parse_embed_allowlist("") == ()
    assert embeds.parse_embed_allowlist("[]") == ()


@pytest.mark.parametrize(
    "raw",
    [
        "not-json",
        "{}",
        json.dumps([{"key": "a", "dashboard_id": "123", "label": "ok", "extra": "x"}]),
        json.dumps([{"key": "Bad Key", "dashboard_id": "123", "label": "ok"}]),
        json.dumps([{"key": "a", "dashboard_id": "123/../../x", "label": "ok"}]),
        json.dumps([{"key": "a", "dashboard_id": "123", "label": "https://evil.example"}]),
        json.dumps([{"key": "a", "dashboard_id": "123", "label": "phx_secret_token_value"}]),
        json.dumps([{"key": "a", "dashboard_id": "123", "label": "ok\nnext"}]),
        json.dumps(
            [
                {"key": "a", "dashboard_id": "1", "label": "one"},
                {"key": "a", "dashboard_id": "2", "label": "duplicate key"},
            ]
        ),
        json.dumps(
            [
                {"key": "a", "dashboard_id": "1", "label": "one"},
                {"key": "b", "dashboard_id": "1", "label": "duplicate id"},
            ]
        ),
        json.dumps(
            [
                {"key": f"dash{i}", "dashboard_id": str(i), "label": "ok"}
                for i in range(embeds.MAX_DASHBOARDS + 1)
            ]
        ),
    ],
)
def test_embed_allowlist_rejects_unsafe_or_unbounded_config(raw):
    with pytest.raises(embeds.EmbedConfigError):
        embeds.parse_embed_allowlist(raw)


def test_embed_config_fails_closed_and_status_has_no_secret(configured):
    state = embeds.embed_status_metadata()
    assert state["enabled"] is True
    assert state["configured"] is True
    assert state["dashboard_count"] == 1
    assert state["public_sharing_used"] is False
    assert state["iframe_allowed"] is False
    assert SECRET not in json.dumps(state)

    configured.setattr(settings, "POSTHOG_EMBED_DASHBOARDS", "https://evil.example/dashboard")
    bad = embeds.embed_status_metadata()
    assert bad["configured"] is False
    assert bad["allowlist_valid"] is False

    configured.setattr(settings, "POSTHOG_EMBED_ENABLED", False)
    configured.setattr(settings, "POSTHOG_EMBED_DASHBOARDS", VALID_DASHBOARDS)
    disabled = embeds.embed_status_metadata()
    assert disabled["enabled"] is False
    assert disabled["configured"] is False


def test_posthog_host_restrictions_reject_ssrf_and_http(configured):
    for bad_host in (
        "http://us.posthog.com",
        "https://evil.example",
        "https://us.posthog.com/path",
        "https://user:pass@us.posthog.com",
        "https://127.0.0.1",
        "https://us.posthog.com.evil.example",
    ):
        configured.setattr(settings, "POSTHOG_API_HOST", bad_host)
        assert posthog.admin_config().configured is False
        assert embeds.embed_status_metadata()["configured"] is False
    configured.setattr(settings, "POSTHOG_API_HOST", "https://eu.posthog.com")
    assert embeds.embed_status_metadata()["configured"] is True


@pytest.mark.asyncio
async def test_admin_status_exposes_embed_metadata_only(configured):
    status = posthog.admin_status()
    assert status["embed_configured"] is True
    assert status["embeds"]["configured"] is True
    assert status["embeds"]["dashboard_count"] == 1
    serialized = json.dumps(status)
    assert SECRET not in serialized
    assert "phx_" not in serialized
    assert "12345" not in serialized  # allowlist id is not echoed in status metadata


@pytest.mark.asyncio
async def test_embeds_route_requires_admin(configured):
    fake_db = _FakeDb()
    app = _app(fake_db, actor=None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/posthog/embeds")
    assert response.status_code == 401
    assert _FakeHttp.calls == []


@pytest.mark.asyncio
async def test_embeds_route_projects_native_dashboard_and_audits(configured):
    fake_db = _FakeDb()
    release_commits_before_upstream: list[int] = []

    def on_stream():
        release_commits_before_upstream.append(fake_db.commits)

    _FakeHttp.on_stream = on_stream
    _FakeHttp.responses = [
        _FakeResponse(
            200,
            {
                "id": "12345",
                "name": "Activation overview",
                "description": "Contact person@example.com",
                "created_at": "2026-12-01T00:00:00Z",
                "updated_at": "2026-12-02T00:00:00Z",
                "share_token": "phc_public_share_token_should_not_surface",
                "embed_url": "https://us.posthog.com/embedded/secret",
                "created_by": {"email": "admin@example.com"},
                "filters": {"properties": [{"key": "email", "value": "person@example.com"}]},
                "tiles": [
                    {
                        "insight": {
                            "id": 99,
                            "short_id": "abc_DEF-1",
                            "name": "Activation trend person@example.com",
                            "description": "phx_secret_token_value",
                            "type": "trends",
                            "filters": {"insight": "TRENDS", "properties": [{"key": "email"}]},
                            "updated_at": "2026-12-02T00:00:00Z",
                            "result": [{"distinct_id": "person-1", "email": "person@example.com"}],
                        }
                    }
                ],
            },
        ),
        _FakeResponse(
            200,
            {
                "id": 99,
                "type": "trends",
                "result": [
                    {
                        "label": "person@example.com",
                        "data": [3, 5, 8],
                        "days": ["2026-12-01", "2026-12-02", "2026-12-03"],
                        "query": "SELECT person@example.com",
                        "breakdown_value": "secret-breakdown",
                    }
                ],
                "filters": {"properties": [{"key": "email", "value": "person@example.com"}]},
                "persons": [{"email": "person@example.com"}],
            },
        ),
    ]
    actor = AdminActor(user_id="admin-1", email="admin@example.com", role="admin")
    app = _app(fake_db, actor)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/posthog/embeds")
    assert response.status_code == 200, response.text
    assert response.headers.get("cache-control") == "no-store"
    body = response.json()
    assert body["status"] == "ok"
    assert body["dashboard_count"] == 1
    assert body["embed_policy"]["public_sharing_used"] is False
    assert body["embed_policy"]["iframe_allowed"] is False
    assert body["embed_policy"]["charts_native"] is True
    assert body["embed_policy"]["chart_data_projected_server_side"] is True
    assert body["embed_policy"]["chart_raw_labels_included"] is False
    assert body["embed_policy"]["chart_queries_included"] is False
    assert body["embed_policy"]["chart_insights_limit"] == embeds.MAX_CHART_INSIGHTS_PER_DASHBOARD
    dashboard = body["dashboards"][0]
    assert dashboard["key"] == "activation"
    assert dashboard["dashboard_id"] == "12345"
    assert dashboard["label"] == "Activation overview"
    assert dashboard["posthog_url"] == "https://us.posthog.com/project/756020/dashboard/12345"
    assert dashboard["chart_insights_limit"] == embeds.MAX_CHART_INSIGHTS_PER_DASHBOARD
    assert dashboard["chart_insights_truncated"] is False
    assert dashboard["insights"] == [
        {
            "id": "99",
            "short_id": "abc_DEF-1",
            "name": "Activation trend [redacted]",
            "description": "[redacted]",
            "type": "trends",
            "updated_at": "2026-12-02T00:00:00Z",
            "last_refresh": None,
            "chart": {
                "status": "ok",
                "kind": "series",
                "series": [
                    {
                        "name": "Series 1",
                        "points": [
                            {"label": "2026-12-01", "value": 3},
                            {"label": "2026-12-02", "value": 5},
                            {"label": "2026-12-03", "value": 8},
                        ],
                        "last": 8,
                        "total": 16,
                    }
                ],
                "truncated": False,
            },
        }
    ]
    serialized = response.text
    for forbidden in (
        SECRET,
        "phc_public_share_token",
        "phx_secret",
        "embedded/secret",
        "person@example.com",
        "distinct_id",
        "share_token",
        "embed_url",
        "result",
        "SELECT",
        "secret-breakdown",
    ):
        assert forbidden not in serialized
    assert "input" not in serialized.lower()
    # DB transaction was released before every upstream HTTP call.
    assert len(_FakeHttp.calls) == 2
    assert release_commits_before_upstream == [1, 1]
    audit_actions = [getattr(row, "action", None) for row in fake_db.added]
    assert "admin.posthog.embeds.read" in audit_actions
    audit = next(row for row in fake_db.added if row.action == "admin.posthog.embeds.read")
    assert audit.event_metadata["outcome"] == "ok"
    assert SECRET not in json.dumps(audit.event_metadata, default=str)
    assert _FakeHttp.calls[0]["url"] == "https://us.posthog.com/api/projects/756020/dashboards/12345/"
    assert _FakeHttp.calls[1]["url"] == "https://us.posthog.com/api/projects/756020/insights/99/"
    assert _FakeHttp.calls[1]["params"] == {"refresh": "force_cache"}
    assert _FakeHttp.calls[1]["headers"]["Authorization"] == f"Bearer {SECRET}"


@pytest.mark.asyncio
async def test_embeds_route_not_configured_makes_no_upstream_call(configured):
    configured.setattr(settings, "POSTHOG_EMBED_ENABLED", False)
    fake_db = _FakeDb()
    app = _app(fake_db, AdminActor(user_id="admin-1", email="admin@example.com", role="admin"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/posthog/embeds")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "not_configured"
    assert _FakeHttp.calls == []
    assert fake_db.added and fake_db.added[0].event_metadata["outcome"] == "not_configured"


@pytest.mark.asyncio
async def test_embeds_route_upstream_error_is_safe_and_audited(configured):
    _FakeHttp.responses = [_FakeResponse(500, body='{"detail":"secret upstream body"}')]
    fake_db = _FakeDb()
    app = _app(fake_db, AdminActor(user_id="admin-1", email="admin@example.com", role="admin"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/posthog/embeds")
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "upstream_error"
    assert "secret upstream body" not in response.text
    assert SECRET not in response.text
    audit = fake_db.added[-1]
    assert audit.event_metadata["outcome"] == "failed"
    assert audit.event_metadata["code"] == "upstream_error"


@pytest.mark.asyncio
async def test_embeds_route_projects_metric_bar_and_short_id_charts(configured):
    insights = [
        {"id": 10, "short_id": "trend_short", "name": "Signups", "type": "number"},
        {"id": 11, "short_id": "bar_short", "name": "Plans", "type": "pie"},
        {"short_id": "short_id_only", "name": "Weekly", "type": "trends"},
    ]
    _FakeHttp.responses = [
        _FakeResponse(200, {"id": "12345", "tiles": [{"insight": item} for item in insights]}),
        _FakeResponse(
            200,
            {"result": {"aggregated_value": 42.5, "label": "person@example.com"}},
        ),
        _FakeResponse(
            200,
            {
                "result": [
                    {
                        "label": "person@example.com",
                        "count": 7,
                        "breakdown_value": "secret-breakdown",
                    },
                    {"label": "billing", "count": 2},
                ]
            },
        ),
        _FakeResponse(
            200,
            {
                "result": [
                    {
                        "label": "person@example.com",
                        "data": [1, 2],
                        "days": ["2026-12-01", "2026-12-02"],
                        "count": 3,
                    }
                ]
            },
        ),
    ]
    fake_db = _FakeDb()
    app = _app(fake_db, AdminActor(user_id="admin-1", email="admin@example.com", role="admin"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/posthog/embeds")
    assert response.status_code == 200, response.text
    body = response.json()
    dashboard = body["dashboards"][0]
    assert dashboard["chart_insights_truncated"] is False
    charts = [item["chart"] for item in dashboard["insights"]]
    assert charts[0] == {"status": "ok", "kind": "metric", "value": 42.5}
    assert charts[1] == {
        "status": "ok",
        "kind": "bar",
        "items": [
            {"label": "Item 1", "value": 7},
            {"label": "Item 2", "value": 2},
        ],
        "truncated": False,
    }
    assert charts[2]["status"] == "ok"
    assert charts[2]["kind"] == "series"
    assert charts[2]["series"][0]["points"] == [
        {"label": "2026-12-01", "value": 1},
        {"label": "2026-12-02", "value": 2},
    ]
    assert [call["url"] for call in _FakeHttp.calls] == [
        "https://us.posthog.com/api/projects/756020/dashboards/12345/",
        "https://us.posthog.com/api/projects/756020/insights/10/",
        "https://us.posthog.com/api/projects/756020/insights/11/",
        "https://us.posthog.com/api/projects/756020/insights/short_id_only/",
    ]
    assert all(call["params"] == {"refresh": "force_cache"} for call in _FakeHttp.calls[1:])
    serialized = response.text
    for forbidden in (
        "person@example.com",
        "secret-breakdown",
        "billing",
        "breakdown_value",
        "SELECT",
    ):
        assert forbidden not in serialized


@pytest.mark.asyncio
async def test_per_insight_failure_degrades_only_that_chart(configured):
    insights = [
        {"id": 1, "name": "Failing", "type": "trends"},
        {"id": 2, "name": "Missing", "type": "trends"},
        {"id": 3, "name": "Healthy", "type": "trends"},
    ]
    _FakeHttp.responses = [
        _FakeResponse(200, {"id": "12345", "tiles": [{"insight": item} for item in insights]}),
        _FakeResponse(500, body='{"detail":"secret upstream body person@example.com"}'),
        _FakeResponse(404, body='{"detail":"not found person@example.com"}'),
        _FakeResponse(
            200,
            {
                "result": [
                    {
                        "label": "person@example.com",
                        "data": [4],
                        "days": ["2026-12-01"],
                    }
                ]
            },
        ),
    ]
    fake_db = _FakeDb()
    app = _app(fake_db, AdminActor(user_id="admin-1", email="admin@example.com", role="admin"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/posthog/embeds")
    assert response.status_code == 200, response.text
    body = response.json()
    charts = [item["chart"] for item in body["dashboards"][0]["insights"]]
    assert charts[0] == {"status": "unavailable", "error_code": "upstream_error"}
    assert charts[1] == {"status": "unavailable", "error_code": "not_found"}
    assert charts[2]["status"] == "ok"
    assert charts[2]["series"][0]["points"] == [{"label": "2026-12-01", "value": 4}]
    for forbidden in ("secret upstream body", "not found person@example.com", "person@example.com"):
        assert forbidden not in response.text


@pytest.mark.asyncio
async def test_chart_fetch_cap_truncates_and_marks_unsupported_or_invalid(configured):
    insights = [
        {"id": 1, "name": "Funnel", "type": "funnels"},
        {"id": 2, "name": "Trend A", "type": "trends"},
        {"id": 3, "name": "Number", "type": "number"},
        {"id": 4, "name": "Bar", "type": "bar"},
        {"id": "notnumeric", "name": "Bad ID", "type": "trends"},
        {"id": 5, "name": "Trend B", "type": "trends"},
        {"id": 6, "name": "Beyond A", "type": "trends"},
        {"id": 7, "name": "Beyond B", "type": "number"},
    ]
    _FakeHttp.responses = [
        _FakeResponse(200, {"id": "12345", "tiles": [{"insight": item} for item in insights]}),
        _FakeResponse(200, {"result": [{"data": [1, 2]}]}),
        _FakeResponse(200, {"result": {"aggregated_value": 9}}),
        _FakeResponse(200, {"result": [{"count": 4}]}),
        _FakeResponse(200, {"result": [{"data": [3]}]}),
    ]
    fake_db = _FakeDb()
    app = _app(fake_db, AdminActor(user_id="admin-1", email="admin@example.com", role="admin"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/admin/posthog/embeds")
    assert response.status_code == 200, response.text
    dashboard = response.json()["dashboards"][0]
    assert dashboard["chart_insights_limit"] == embeds.MAX_CHART_INSIGHTS_PER_DASHBOARD
    assert dashboard["chart_insights_truncated"] is True
    charts = [item["chart"] for item in dashboard["insights"]]
    assert charts[0] == {"status": "unsupported_type"}
    assert charts[1]["status"] == "ok"
    assert charts[2] == {"status": "ok", "kind": "metric", "value": 9}
    assert charts[3] == {
        "status": "ok",
        "kind": "bar",
        "items": [{"label": "Item 1", "value": 4}],
        "truncated": False,
    }
    assert charts[4] == {"status": "unavailable", "error_code": "invalid_insight_id"}
    assert charts[5]["status"] == "ok"
    assert charts[6] == {"status": "not_fetched"}
    assert charts[7] == {"status": "not_fetched"}
    insight_urls = [call["url"] for call in _FakeHttp.calls[1:]]
    assert insight_urls == [
        "https://us.posthog.com/api/projects/756020/insights/2/",
        "https://us.posthog.com/api/projects/756020/insights/3/",
        "https://us.posthog.com/api/projects/756020/insights/4/",
        "https://us.posthog.com/api/projects/756020/insights/5/",
    ]


def test_chart_projection_bounds_series_points_values_and_drops_upstream_labels():
    from datetime import date, timedelta

    dates = [(date(2025, 1, 1) + timedelta(days=index)).isoformat() for index in range(120)]
    raw_result = [
        {
            "label": "person@example.com",
            "breakdown_value": "secret-breakdown",
            "data": [1] * 120,
            "days": dates,
            "query": "SELECT secret",
            "persons": [{"email": "person@example.com"}],
            "url": "https://evil.example/secret",
            "token": "phx_secret_token",
        },
        {
            "label": "phx_secret",
            "data": [1, 2, 3],
            "days": ["2026-12-01", "person@example.com", "2026-13-99"],
        },
        {"data": [1, -5, 10**18, 3], "label": "secret-label"},
        {"data": [5]},
        {"data": [6]},
        {"data": [7]},
        {"data": [8]},
        {"data": [9]},
    ]
    chart = embeds._project_chart(
        "trends",
        {
            "result": raw_result,
            "query": "SELECT person@example.com",
            "filters": {"properties": [{"key": "email", "value": "person@example.com"}]},
            "persons": [{"email": "person@example.com"}],
        },
    )
    assert chart["status"] == "ok"
    assert chart["kind"] == "series"
    assert chart["truncated"] is True
    assert len(chart["series"]) == embeds.MAX_CHART_SERIES
    assert [series["name"] for series in chart["series"]] == [
        f"Series {index}" for index in range(1, embeds.MAX_CHART_SERIES + 1)
    ]
    first = chart["series"][0]
    assert len(first["points"]) == embeds.MAX_CHART_POINTS
    assert first["points"][0] == {"label": dates[30], "value": 1}
    assert first["points"][-1] == {"label": dates[119], "value": 1}
    assert first["last"] == 1
    assert first["total"] <= embeds.MAX_CHART_VALUE
    assert chart["series"][1]["points"] == [{"label": "2026-12-01", "value": 1}]
    assert chart["series"][2]["points"] == [
        {"label": "Point 1", "value": 1},
        {"label": "Point 2", "value": 3},
    ]
    import re

    for series in chart["series"]:
        assert len(series["points"]) <= embeds.MAX_CHART_POINTS
        assert series["last"] <= embeds.MAX_CHART_VALUE
        assert series["total"] <= embeds.MAX_CHART_VALUE
        for point in series["points"]:
            assert 0 <= point["value"] <= embeds.MAX_CHART_VALUE
            assert re.fullmatch(r"^\d{4}-\d{2}-\d{2}$", point["label"]) or re.fullmatch(
                r"^Point [1-9][0-9]*$", point["label"]
            )
    serialized = json.dumps(chart)
    for forbidden in (
        "person@example.com",
        "secret-breakdown",
        "secret-label",
        "SELECT",
        "phx_secret",
        "evil.example",
        "breakdown_value",
        "distinct_id",
        "query",
        "filter",
        "person",
        "token",
    ):
        assert forbidden not in serialized

    clamped = embeds._project_chart(
        "trends",
        {"result": [{"data": [embeds.MAX_CHART_VALUE, embeds.MAX_CHART_VALUE]}]},
    )
    assert clamped["series"][0]["last"] == embeds.MAX_CHART_VALUE
    assert clamped["series"][0]["total"] == embeds.MAX_CHART_VALUE

    invalid = embeds._project_chart(
        "trends",
        {
            "result": [
                {
                    "data": [-1, embeds.MAX_CHART_VALUE + 1, float("nan"), float("inf"), "1", True]
                }
            ]
        },
    )
    assert invalid == {"status": "unavailable", "error_code": "invalid_numeric_data"}

    bar = embeds._project_chart(
        "pie",
        {
            "result": [
                {"label": f"person{index}@example.com", "count": index + 1, "breakdown": "secret"}
                for index in range(20)
            ]
        },
    )
    assert bar["status"] == "ok"
    assert bar["kind"] == "bar"
    assert bar["truncated"] is True
    assert len(bar["items"]) == embeds.MAX_CHART_ITEMS
    assert bar["items"][0] == {"label": "Item 1", "value": 1}
    assert "person" not in json.dumps(bar)
    assert "secret" not in json.dumps(bar)

    assert embeds._project_chart("number", {"result": {"aggregated_value": 12}}) == {
        "status": "ok",
        "kind": "metric",
        "value": 12,
    }
    assert embeds._project_chart("number", {"result": 7}) == {
        "status": "ok",
        "kind": "metric",
        "value": 7,
    }
    assert embeds._project_chart("number", {"result": {"aggregated_value": -1}}) == {
        "status": "unavailable",
        "error_code": "invalid_numeric_data",
    }
    assert embeds._project_chart("funnels", {"result": [{"count": 1}]}) == {
        "status": "unsupported_type"
    }


def test_modern_insight_query_display_mapping_and_real_chart_shapes():
    for display, expected in (
        ("ActionsTable", "bar"),
        ("ActionsBarValue", "bar"),
        ("ActionsPie", "pie"),
        ("BoldNumber", "bold_number"),
        ("ActionsLineGraph", "trends"),
        ("ActionsAreaGraph", "trends"),
        ("ActionsBar", "trends"),
    ):
        insight = {
            "id": "99",
            "short_id": "abc_1",
            "name": "Modern saved insight",
            "query": {
                "kind": "InsightVizNode",
                "source": {
                    "kind": "TrendsQuery",
                    "trendsFilter": {"display": display},
                    "series": [{"event": "person@example.com"}],
                },
            },
            "filters": {},
        }
        normalized = embeds._normalize_insight(insight)
        assert normalized is not None
        assert normalized["type"] == expected
        serialized = json.dumps(normalized)
        assert "person@example.com" not in serialized
        assert "InsightVizNode" not in serialized

    assert embeds._normalize_insight_type({"filters": {"display": "ActionsTable"}}) == "bar"
    assert (
        embeds._normalize_insight_type(
            {"query": {"kind": "InsightVizNode", "source": {"kind": "FunnelsQuery"}}}
        )
        == "funnels"
    )
    # Explicit legacy type remains a fallback for existing fixtures.
    assert embeds._normalize_insight_type({"type": "trends"}) == "trends"

    metric_bar = embeds._project_chart(
        "bar", {"result": [{"count": 0, "aggregated_value": 7}]}
    )
    assert metric_bar == {
        "status": "ok",
        "kind": "bar",
        "items": [{"label": "Item 1", "value": 7}],
        "truncated": False,
    }

    hourly = embeds._project_chart(
        "trends",
        {
            "result": [
                {
                    "data": [2, 4],
                    "days": ["2026-12-01T00:00:00Z", "2026-12-01T01:00:00Z"],
                }
            ]
        },
    )
    assert hourly["status"] == "ok"
    assert [point["label"] for point in hourly["series"][0]["points"]] == [
        "2026-12-01",
        "2026-12-01",
    ]
    assert hourly["series"][0]["total"] == 6

    partially_dropped = embeds._project_chart(
        "trends", {"result": [{"data": [2, -1, 3]}]}
    )
    assert partially_dropped["status"] == "ok"
    assert partially_dropped["truncated"] is True
    assert [point["value"] for point in partially_dropped["series"][0]["points"]] == [2, 3]


def test_embed_panel_has_no_iframe_public_token_or_csp_broadening():
    root = Path(__file__).resolve().parents[2]
    component = (root / "frontend/src/components/admin/AdminPostHogEmbeds.tsx").read_text(
        encoding="utf-8"
    )
    page = (root / "frontend/src/app/admin/page.tsx").read_text(encoding="utf-8")
    api_client = (root / "frontend/src/lib/api-client.ts").read_text(encoding="utf-8")
    service = (root / "backend/app/services/posthog_embed_service.py").read_text(
        encoding="utf-8"
    )
    docs = (root / "docs/POSTHOG.md").read_text(encoding="utf-8")
    next_config = (root / "frontend/next.config.js").read_text(encoding="utf-8")
    assert "<iframe" not in component
    assert "dangerouslySetInnerHTML" not in component
    assert "posthog-js" not in component
    assert "/embedded/" not in component
    assert "getAdminPostHogEmbeds" in component
    assert "AdminPostHogEmbeds" in page
    assert "/admin/posthog/embeds" in api_client
    assert "share_token" not in service
    assert "public-token caveat" in docs.lower()
    assert "frame-src" not in next_config
    assert "frame-src" not in docs or "no CSP" in docs
