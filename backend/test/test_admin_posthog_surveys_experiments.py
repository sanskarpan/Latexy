"""Admin PostHog surveys/experiments controls and first-party samples (#2167).

These tests avoid the database and network. They cover the fail-closed
configured state, allowlisted proxy projections, no token/key exposure, bounded
pagination, targeting filters, five-user suppression, free-text withholding,
contract validation and audit route evidence.
"""

from __future__ import annotations

import inspect
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.api import admin_posthog_controls_routes as routes
from app.core.config import settings
from app.services import posthog_admin_service as posthog
from app.services import survey_experiment_events_service as samples


class _FakeResponse:
    def __init__(self, status_code: int, payload=None):
        self.status_code = status_code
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


class _FakeClient:
    calls: list[tuple[str, str, dict]] = []
    responses: list[_FakeResponse] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    def stream(self, method, url, **kwargs):
        self.__class__.calls.append((method, url, kwargs))
        response = self.__class__.responses.pop(0)
        return _FakeStream(response)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", "phx_secret_value_123456")
    monkeypatch.setattr(settings, "POSTHOG_PROJECT_ID", "756020")
    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "https://us.posthog.com")
    monkeypatch.setattr(settings, "POSTHOG_HOST", "https://us.i.posthog.com")
    monkeypatch.setattr(settings, "POSTHOG_QUERY_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(settings, "POSTHOG_QUERY_MAX_RESPONSE_BYTES", 64 * 1024)
    _FakeClient.calls = []
    _FakeClient.responses = []
    monkeypatch.setattr(posthog.httpx, "AsyncClient", _FakeClient)
    return monkeypatch


def test_unconfigured_status_fails_closed_without_exposing_key(monkeypatch):
    monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", "")
    monkeypatch.setattr(settings, "POSTHOG_PROJECT_ID", "756020")
    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "")
    monkeypatch.setattr(settings, "POSTHOG_HOST", "https://us.i.posthog.com")
    state = posthog.admin_status()
    assert state["configured"] is False
    assert state["status"] == "not_configured"
    assert state["personal_api_key_configured"] is False
    assert state["api_host"] == "https://us.posthog.com"
    assert "POSTHOG_PERSONAL_API_KEY" in state["missing"]
    assert state["links"] is None
    serialized = json.dumps(state)
    assert "phx_" not in serialized
    assert '"api_key":' not in serialized
    assert "secret_value" not in serialized


@pytest.mark.asyncio
async def test_unconfigured_proxy_makes_no_upstream_request(configured):
    configured.setattr(settings, "POSTHOG_PERSONAL_API_KEY", "")
    with pytest.raises(posthog.PostHogNotConfigured) as exc:
        await posthog.list_surveys(limit=10, offset=0)
    assert exc.value.code == "not_configured"
    assert exc.value.status_code == 503
    assert _FakeClient.calls == []


def test_api_host_must_be_allowlisted_https(monkeypatch):
    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "http://us.posthog.com")
    assert posthog.admin_status()["configured"] is False
    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "https://evil.example")
    assert posthog.admin_status()["configured"] is False
    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "https://us.posthog.com/path")
    assert posthog.admin_status()["configured"] is False
    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "https://eu.posthog.com")
    assert posthog.admin_status()["api_host"] == "https://eu.posthog.com"


@pytest.mark.asyncio
async def test_list_surveys_projects_safe_fields_and_targeting(configured):
    _FakeClient.responses = [
        _FakeResponse(
            200,
            {
                "count": 1,
                "next": None,
                "results": [
                    {
                        "id": "0199-survey",
                        "name": "Upgrade feedback",
                        "description": "Contact person@example.com for details",
                        "type": "popover",
                        "start_date": "2026-01-01T00:00:00Z",
                        "end_date": None,
                        "archived": False,
                        "created_by": {
                            "email": "admin@example.com",
                            "distinct_id": "admin-1",
                        },
                        "linked_flag": {
                            "key": "survey-plan-pro",
                            "filters": {
                                "groups": [
                                    {
                                        "properties": [
                                            {
                                                "key": "plan",
                                                "operator": "exact",
                                                "value": ["pro"],
                                            },
                                            {
                                                "key": "feature_key",
                                                "operator": "exact",
                                                "value": ["compile"],
                                            },
                                        ]
                                    }
                                ]
                            },
                        },
                        "questions": [
                            {
                                "id": "q1",
                                "type": "single_choice",
                                "question": "How useful was Latexy?",
                                "choices": ["Very", "Somewhat", {"label": "Not really"}],
                            }
                        ],
                        "conditions": {"url": "https://app.example/secret"},
                    }
                ],
            },
        )
    ]
    result = await posthog.list_surveys(
        limit=10, offset=0, status="running", search="Upgrade", plan="pro", feature="compile"
    )
    method, url, kwargs = _FakeClient.calls[0]
    assert method == "GET"
    assert url == "https://us.posthog.com/api/projects/756020/surveys/"
    assert kwargs["params"] == {
        "limit": 10,
        "offset": 0,
        "status": "running",
        "search": "Upgrade",
    }
    assert kwargs["headers"]["Authorization"].startswith("Bearer phx_secret_value")
    assert result["count"] == 1
    assert result["surveys"][0]["id"] == "0199-survey"
    assert result["surveys"][0]["status"] == "running"
    assert result["surveys"][0]["targeting"] == {
        "plans": ["pro"],
        "features": ["compile"],
        "source": "posthog_flag_filters",
    }
    assert result["surveys"][0]["questions"][0]["choices"][2]["label"] == "Not really"
    serialized = json.dumps(result)
    assert "person@example.com" not in serialized
    assert "admin@example.com" not in serialized
    assert "admin-1" not in serialized
    assert "created_by" not in serialized
    assert "conditions" not in serialized
    assert "phx_secret_value" not in serialized


@pytest.mark.asyncio
async def test_targeting_filter_removes_non_matching_items(configured):
    _FakeClient.responses = [
        _FakeResponse(
            200,
            {
                "count": 2,
                "next": None,
                "results": [
                    {
                        "id": "s1",
                        "name": "Pro survey",
                        "linked_flag": {
                            "filters": {
                                "properties": [
                                    {"key": "plan", "operator": "exact", "value": ["pro"]}
                                ]
                            }
                        },
                    },
                    {"id": "s2", "name": "All survey"},
                ],
            },
        )
    ]
    result = await posthog.list_surveys(plan="pro")
    assert [item["id"] for item in result["surveys"]] == ["s1"]
    assert result["filtered_out"] == 1


@pytest.mark.asyncio
async def test_list_experiments_projects_variants_metrics_and_guardrails(configured):
    _FakeClient.responses = [
        _FakeResponse(
            200,
            {
                "count": 1,
                "next": None,
                "results": [
                    {
                        "id": 42,
                        "name": "Checkout copy",
                        "description": "Test <b>copy</b>",
                        "status": "running",
                        "type": "web",
                        "conclusion": "inconclusive",
                        "features_flag_key": "ignored",
                        "feature_flag_key": "exp-checkout-copy",
                        "feature_flag": {
                            "key": "exp-checkout-copy",
                            "filters": {
                                "groups": [
                                    {
                                        "properties": [
                                            {
                                                "key": "plan_family",
                                                "operator": "exact",
                                                "value": ["pro", "team"],
                                            }
                                        ]
                                    }
                                ],
                                "multivariate": {
                                    "variants": [
                                        {
                                            "key": "control",
                                            "name": "Control",
                                            "rollout_percentage": 50,
                                            "payload": "secret payload",
                                        },
                                        {
                                            "key": "treatment",
                                            "name": "Treatment",
                                            "rollout_percentage": 50,
                                        },
                                    ]
                                },
                            },
                        },
                        "metrics": [{"name": "Checkout started", "metric_type": "funnel"}],
                        "metrics_secondary": [
                            {"name": "Compile error rate", "metric_type": "mean"}
                        ],
                        "created_by": {"email": "owner@example.com"},
                    }
                ],
            },
        )
    ]
    result = await posthog.list_experiments(
        limit=5, offset=0, status="running", plan="pro"
    )
    assert result["count"] == 1
    experiment = result["experiments"][0]
    assert experiment["id"] == "42"
    assert experiment["feature_flag_key"] == "exp-checkout-copy"
    assert experiment["targeting"] == {
        "plans": ["pro", "team"],
        "features": [],
        "source": "posthog_flag_filters",
    }
    assert [variant["key"] for variant in experiment["variants"]] == [
        "control",
        "treatment",
    ]
    assert experiment["guardrails"] == ["Compile error rate"]
    assert experiment["metrics"][0]["role"] == "primary"
    serialized = json.dumps(result)
    assert "payload" not in serialized
    assert "owner@example.com" not in serialized
    assert "created_by" not in serialized
    assert "phx_secret_value" not in serialized


@pytest.mark.asyncio
async def test_survey_responses_are_aggregate_only_and_suppress_small_counts(configured):
    _FakeClient.responses = [
        _FakeResponse(
            200,
            {
                "has_more": False,
                "results": [
                    {
                        "uuid": "resp-1",
                        "distinct_id": "person-1",
                        "session_id": "sess-1",
                        "submitted_at": "2026-01-01T00:00:00Z",
                        "answers": [
                            {
                                "question_id": "q1",
                                "question_type": "open",
                                "question_text": "Tell us more",
                                "answer": "my private free text person@example.com",
                            },
                            {
                                "question_id": "q2",
                                "question_type": "rating",
                                "answer": 9,
                            },
                        ],
                        "extra": {"current_url": "https://latexy.xyz/r/secret"},
                    },
                    {
                        "uuid": "resp-2",
                        "distinct_id": "person-2",
                        "answers": [
                            {"question_id": "q2", "question_type": "rating", "answer": 9}
                        ],
                    },
                ],
            },
        )
    ]
    result = await posthog.survey_responses_summary("survey-1", limit=50, offset=0)
    assert result["mode"] == "aggregate_only"
    assert result["text_answers_withheld"] == 1
    assert result["respondents"] is None
    assert result["respondents_suppressed"] is True
    questions = {item["question_id"]: item for item in result["questions"]}
    assert questions["q1"]["answered"] is None
    assert questions["q1"]["text_answers_withheld"] == 1
    assert questions["q2"]["answered"] is None
    assert questions["q2"]["answered_suppressed"] is True
    assert questions["q2"]["numeric_answers"] is None
    assert questions["q2"]["score_counts"] == {"9": None}
    assert questions["q2"]["score_counts_suppressed"] is True
    serialized = json.dumps(result)
    assert "person-1" not in serialized
    assert "sess-1" not in serialized
    assert "private free text" not in serialized
    assert "latexy.xyz" not in serialized
    assert "resp-1" not in serialized
    _, url, kwargs = _FakeClient.calls[0]
    assert url == "https://us.posthog.com/api/projects/756020/surveys/survey-1/responses/"
    assert kwargs["params"] == {"limit": 50, "offset": 0, "exclude_archived": "true"}


@pytest.mark.asyncio
async def test_mutations_require_confirmation_and_use_fixed_paths(configured):
    _FakeClient.responses = [
        _FakeResponse(200, {"id": "survey-1", "name": "Survey", "end_date": "2026-01-01T00:00:00Z"}),
        _FakeResponse(200, {"id": 42, "name": "Exp", "status": "stopped"}),
    ]
    paused = await posthog.pause_survey(
        "survey-1", reason="Pause during incident", confirm=True
    )
    assert paused["action"] == "paused"
    paused_exp = await posthog.stop_experiment(
        42, reason="Stop experiment", confirm=True
    )
    assert paused_exp["action"] == "stopped"
    assert _FakeClient.calls[0][0] == "PATCH"
    assert _FakeClient.calls[0][1].endswith(
        "/api/projects/756020/surveys/survey-1/"
    )
    assert "end_date" in _FakeClient.calls[0][2]["json"]
    assert _FakeClient.calls[1][0] == "POST"
    assert _FakeClient.calls[1][1].endswith(
        "/api/projects/756020/experiments/42/end/"
    )

    with pytest.raises(posthog.PostHogValidationError):
        await posthog.pause_survey("survey-1", reason="A valid reason", confirm=False)
    with pytest.raises(posthog.PostHogValidationError):
        await posthog.pause_survey("survey-1", reason="x", confirm=True)
    with pytest.raises(posthog.PostHogValidationError):
        await posthog.get_survey("../other")


@pytest.mark.asyncio
async def test_upstream_errors_do_not_echo_body_or_key(configured):
    _FakeClient.responses = [
        _FakeResponse(401, {"detail": "invalid key phx_secret_value_123456"})
    ]
    with pytest.raises(posthog.PostHogUpstreamError) as exc:
        await posthog.list_experiments()
    message = str(exc.value)
    assert "phx_" not in message
    assert "invalid key" not in message
    assert "PostHog request failed" in message


def test_validation_bounds_pagination_search_and_targeting():
    with pytest.raises(posthog.PostHogValidationError):
        posthog._validated_limit_offset(101, 0)
    with pytest.raises(posthog.PostHogValidationError):
        posthog._validated_limit_offset(10, -1)
    with pytest.raises(posthog.PostHogValidationError):
        posthog._validated_search("person@example.com")
    with pytest.raises(posthog.PostHogValidationError):
        posthog._validated_search("a" * 101)
    with pytest.raises(posthog.PostHogValidationError):
        posthog._validated_target("enterprise", None)
    with pytest.raises(posthog.PostHogValidationError):
        posthog._validated_target(None, "not_a_feature")


@pytest.mark.asyncio
async def test_first_party_event_validation_rejects_pii_and_document_fields():
    with pytest.raises(samples.SurveyExperimentEventError):
        await samples.record_event(
            None,  # type: ignore[arg-type]
            user_id="u1",
            anonymous_id="anon-1",
            item_type="survey",
            item_id="survey-1",
            event="completion",
            feature_key="not_a_feature",
        )
    with pytest.raises(samples.SurveyExperimentEventError):
        await samples.record_event(
            None,  # type: ignore[arg-type]
            user_id="u1",
            anonymous_id="anon-1",
            item_type="experiment",
            item_id="exp-1",
            event="dismissal",
        )
    with pytest.raises(samples.SurveyExperimentEventError):
        await samples.record_event(
            None,  # type: ignore[arg-type]
            user_id="u1",
            anonymous_id="person@example.com",
            item_type="survey",
            item_id="survey-1",
            event="exposure",
        )
    with pytest.raises(samples.SurveyExperimentEventError):
        await samples.record_event(
            None,  # type: ignore[arg-type]
            user_id="u1",
            anonymous_id="anon-1",
            item_type="survey",
            item_id="survey-1",
            event="completion",
            score=11,
        )

    model = routes.SurveyExperimentEventRequest(
        anonymous_id="anon-1",
        item_type="survey",
        item_id="survey-1",
        event="completion",
        feature_key="compile",
        surface="dashboard",
        score=9,
    )
    assert model.model_dump()["score"] == 9
    fields = set(routes.SurveyExperimentEventRequest.model_fields)
    assert "email" not in fields
    assert "document" not in fields
    assert "free_text" not in fields
    assert "replay" not in fields


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _FakeDb:
    def __init__(self, rows):
        self.rows = rows
        self.added = []
        self.commits = 0

    async def execute(self, *args, **kwargs):
        return _FakeResult(self.rows)

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_record_event_requires_consent_and_stores_no_raw_identifier(monkeypatch):
    db = _FakeDb([])

    async def consent(_db, _anonymous_id):
        return "denied"

    monkeypatch.setattr(samples, "_latest_consent_decision", consent)
    with pytest.raises(samples.SurveyExperimentConsentRequired):
        await samples.record_event(
            db,
            user_id="user-1",
            anonymous_id="anon-1",
            item_type="survey",
            item_id="survey-1",
            event="exposure",
        )

    async def granted(_db, _anonymous_id):
        return "granted"

    async def plan(_db, _user_id):
        return "pro"

    monkeypatch.setattr(samples, "_latest_consent_decision", granted)
    monkeypatch.setattr(samples, "_plan_family_for_user", plan)
    result = await samples.record_event(
        db,
        user_id="user-1",
        anonymous_id="anon-1",
        item_type="survey",
        item_id="survey-1",
        event="completion",
        feature_key="compile",
        surface="dashboard",
        score=9,
    )
    assert result == {"accepted": 1, "duplicate": 0, "window": result["window"]}
    stored = db.added[0]
    assert stored.ip_address is None
    assert stored.user_agent is None
    assert stored.device_fingerprint is None
    assert stored.event_metadata == {
        "item_type": "survey",
        "item_id": "survey-1",
        "event": "completion",
        "plan_family": "pro",
        "window": result["window"],
        "source": samples.SOURCE,
        "feature_key": "compile",
        "surface": "dashboard",
        "score": 9,
    }
    assert "anon-1" not in json.dumps(stored.event_metadata)
    assert "user-1" not in json.dumps(stored.event_metadata)


@pytest.mark.asyncio
async def test_sample_report_suppresses_small_groups_and_has_no_per_user_rows():
    now = datetime(2026, 2, 1, 12, 0, tzinfo=timezone.utc)
    rows = []
    for index in range(5):
        rows.append(
            (
                "posthog_survey_exposed",
                f"user-{index}",
                now - timedelta(hours=1),
                {
                    "item_type": "survey",
                    "item_id": "survey-1",
                    "event": "exposure",
                    "plan_family": "pro",
                    "feature_key": "compile",
                    "window": "2026-02-01",
                },
            )
        )
    for index in range(2):
        rows.append(
            (
                "posthog_survey_completed",
                f"user-{index}",
                now - timedelta(minutes=30),
                {
                    "item_type": "survey",
                    "item_id": "survey-1",
                    "event": "completion",
                    "plan_family": "pro",
                    "feature_key": "compile",
                    "score": 9,
                    "window": "2026-02-01",
                },
            )
        )
    # A second item with only one exposure (entirely suppressed).
    rows.append(
        (
            "posthog_experiment_exposed",
            "user-99",
            now - timedelta(minutes=20),
            {
                "item_type": "experiment",
                "item_id": "exp-7",
                "event": "exposure",
                "plan_family": "free",
                "window": "2026-02-01",
            },
        )
    )
    report = await samples.sample_report(_FakeDb(rows), days=30, now=now)
    assert report["minimum_sample"] == 5
    items = {(item["item_type"], item["item_id"]): item for item in report["items"]}
    survey = items[("survey", "survey-1")]
    assert survey["sample_size"] == 5
    assert survey["exposures"] == 5
    assert survey["completions"] is None
    assert survey["suppressed"] is True
    assert survey["minimum_sample_met"] is True
    assert survey["completion_rate_pct"] is None
    assert survey["score_avg"] is None
    assert survey["plans"][0]["plan_family"] == "pro"
    assert survey["plans"][0]["exposure"] == 5
    assert survey["plans"][0]["completion"] is None
    experiment = items[("experiment", "exp-7")]
    assert experiment["sample_size"] is None
    assert experiment["suppressed"] is True
    assert experiment["minimum_sample_met"] is False
    serialized = json.dumps(report)
    assert "user-0" not in serialized
    assert "user-99" not in serialized
    assert '"anonymous_id":' not in serialized
    assert '"user_id":' not in serialized


def test_admin_routes_are_admin_gated_and_mutations_have_audit_evidence():
    mutating = []
    for router in (routes.admin_router, routes.router):
        for route in router.routes:
            path = getattr(route, "path", "")
            methods = set(getattr(route, "methods", None) or set())
            source = inspect.getsource(route.endpoint)
            if path.startswith("/admin/"):
                assert "require_admin_actor" in source, path
                if methods & {"POST", "PUT", "PATCH", "DELETE"}:
                    mutating.append(path)
                    assert (
                        "record_admin_audit" in source or "_record_admin_audit" in source
                    ), path
    assert any("surveys" in path for path in mutating)
    assert any("experiments" in path for path in mutating)

    route_source = Path(routes.__file__).read_text(encoding="utf-8")
    assert "PostHog personal API key" not in route_source or "never" in route_source
    assert "/hogql" not in route_source
    assert "sql" not in route_source.lower() or "sql/hogql" in route_source.lower()
    assert "POSTHOG_PERSONAL_API_KEY" not in route_source
    assert "Authorization" not in route_source


class _AuditDb(_FakeDb):
    def __init__(self, rows=None):
        super().__init__(rows or [])
        self.flushed = 0
        self.refreshed = []

    async def flush(self):
        self.flushed += 1

    async def rollback(self):
        pass

    async def refresh(self, item):
        self.refreshed.append(item)


@pytest.mark.asyncio
async def test_admin_routes_fail_closed_with_503_and_status_reports_missing(monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.database.connection import get_db
    from app.middleware.auth_middleware import require_admin_actor
    from app.services.admin_audit_service import AdminActor

    monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", "")
    monkeypatch.setattr(settings, "POSTHOG_PROJECT_ID", "756020")
    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "")
    monkeypatch.setattr(settings, "POSTHOG_HOST", "https://us.i.posthog.com")
    app = FastAPI()
    app.include_router(routes.admin_router)
    app.include_router(routes.router)
    fake_db = _AuditDb()
    actor = AdminActor(user_id="admin-1", email="admin@example.com", role="admin")

    async def override_admin():
        return actor

    async def override_user():
        return "user-1"

    async def override_db():
        yield fake_db

    app.dependency_overrides[require_admin_actor] = override_admin
    app.dependency_overrides[get_db] = override_db
    from app.middleware.auth_middleware import get_current_user_required

    app.dependency_overrides[get_current_user_required] = override_user

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        status_response = await client.get("/admin/posthog/status")
        assert status_response.status_code == 200
        assert status_response.json()["configured"] is False
        assert status_response.json()["status"] == "not_configured"

        survey_response = await client.get("/admin/posthog/surveys")
        assert survey_response.status_code == 503
        detail = survey_response.json()["detail"]
        assert detail["code"] == "not_configured"
        assert detail["status"] == "not_configured"
        assert "phx_" not in survey_response.text

        experiment_response = await client.get("/admin/posthog/experiments")
        assert experiment_response.status_code == 503

        samples_response = await client.get("/admin/posthog/samples")
        assert samples_response.status_code == 200
        assert samples_response.json()["items"] == []

        mutation = await client.post(
            "/admin/posthog/surveys/survey-1/pause",
            json={"reason": "Pause during incident", "confirm": True},
        )
        assert mutation.status_code == 503
        assert mutation.json()["detail"]["code"] == "not_configured"
        assert any(
            getattr(row, "action", None) == "admin.posthog.survey.pause"
            for row in fake_db.added
        )

        bad_mutation = await client.post(
            "/admin/posthog/experiments/42/stop",
            json={"reason": "Stop", "confirm": False},
        )
        assert bad_mutation.status_code == 422

        bad_event = await client.post(
            "/analytics/posthog/events",
            json={
                "anonymous_id": "anon-1",
                "item_type": "survey",
                "item_id": "survey-1",
                "event": "exposure",
                "email": "person@example.com",
            },
        )
        assert bad_event.status_code == 422
