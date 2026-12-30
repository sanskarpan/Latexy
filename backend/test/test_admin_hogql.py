"""Admin HogQL template proxy tests (#2169 / #2182).

Uses the real FastAPI route and database-backed admin auth plus a mocked
PostHog HTTP client. No real PostHog request is made. Covers authorization,
template/parameter allowlists, read-only/PII rejection, bounded execution,
per-actor rate limiting, safe missing-key behavior, key/error redaction,
audit hashing, and small-cohort suppression.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.redis import redis_manager
from app.services import admin_hogql_service as hogql

SECRET_KEY = "test-hogql-api-key-placeholder"
BASE = datetime.now(timezone.utc)


class _FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        body: bytes | str = b"{}",
        headers: dict[str, str] | None = None,
        delay: float = 0.0,
    ) -> None:
        self.status_code = status_code
        self.body = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = headers or {}
        self.delay = delay

    async def __aenter__(self) -> "_FakeResponse":
        if self.delay:
            await asyncio.sleep(self.delay)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def aiter_bytes(self, chunk_size: int | None = None):
        if chunk_size and chunk_size > 0:
            for offset in range(0, len(self.body), chunk_size):
                yield self.body[offset : offset + chunk_size]
        else:
            yield self.body


class _FakeAsyncClient:
    def __init__(self, factory, calls: list[dict[str, Any]], on_stream=None) -> None:
        self._factory = factory
        self._calls = calls
        self._on_stream = on_stream

    async def __aenter__(self) -> "_FakeAsyncClient":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    def stream(self, method: str, url: str, *, headers=None, json=None, **kwargs):
        if self._on_stream is not None:
            self._on_stream()
        self._calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers or {}),
                "json": json,
            }
        )
        return self._factory()


def _mock_posthog(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status_code: int = 200,
    payload: Any = None,
    body: bytes | str | None = None,
    headers: dict[str, str] | None = None,
    delay: float = 0.0,
    on_stream=None,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    if body is None:
        body = json.dumps(payload if payload is not None else {"results": [], "columns": []}).encode()
    response = _FakeResponse(
        status_code=status_code,
        body=body,
        headers=headers,
        delay=delay,
    )
    monkeypatch.setattr(
        hogql.httpx,
        "AsyncClient",
        lambda timeout=None, **kwargs: _FakeAsyncClient(lambda: response, calls, on_stream),
    )
    return calls


async def _create_user(db: AsyncSession, *, role: str = "user") -> tuple[str, dict[str, str]]:
    user_id = str(uuid.uuid4())
    email = f"test_admin_hogql_{user_id.replace('-', '')}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, created_at, updated_at) "
            "VALUES (:id, :email, 'HogQL User', :role, true, 'pro', 'active', false, :now, :now)"
        ),
        {"id": user_id, "email": email, "role": role, "now": BASE},
    )
    token = f"test_sess_hogql_{uuid.uuid4().hex}"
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


async def _admin_headers(db: AsyncSession) -> tuple[str, dict[str, str]]:
    return await _create_user(db, role="admin")


async def _audit_rows(db: AsyncSession, actor_user_id: str) -> list[dict[str, Any]]:
    result = await db.execute(
        text(
            "SELECT action, target_type, target_id, reason, event_metadata "
            "FROM admin_audit_log WHERE actor_user_id = :uid ORDER BY created_at DESC"
        ),
        {"uid": actor_user_id},
    )
    return [dict(row._mapping) for row in result.fetchall()]


@pytest.fixture(autouse=True)
def _configure_hogql(monkeypatch: pytest.MonkeyPatch):
    hogql.admin_hogql_rate_limiter.reset()
    hogql.admin_hogql_denial_limiter.reset()
    monkeypatch.setattr(redis_manager, "redis_client", None)
    monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", SECRET_KEY)
    monkeypatch.setattr(settings, "POSTHOG_PROJECT_ID", "756020")
    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "https://posthog.example.test")
    monkeypatch.setattr(settings, "POSTHOG_HOST", "https://us.i.posthog.com")
    monkeypatch.setattr(settings, "POSTHOG_QUERY_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(settings, "POSTHOG_QUERY_MAX_RESPONSE_BYTES", 262144)
    monkeypatch.setattr(settings, "ADMIN_HOGQL_RATE_LIMIT_PER_MINUTE", 20)
    yield
    hogql.admin_hogql_rate_limiter.reset()
    hogql.admin_hogql_denial_limiter.reset()


@pytest.mark.asyncio
async def test_admin_only_authz_and_successful_template_query(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    calls = _mock_posthog(
        monkeypatch,
        payload={
            "columns": ["day", "events", "users"],
            "results": [["2026-12-01", 12, 7]],
        },
    )

    anonymous = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
    )
    assert anonymous.status_code == 401

    user_id, user_headers = await _create_user(db_session, role="user")
    forbidden = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
        headers=user_headers,
    )
    assert forbidden.status_code == 403, forbidden.text
    denied_rows = await _audit_rows(db_session, user_id)
    assert any(
        row["action"] == "admin.hogql.query.denied" and row["reason"] == "non_admin"
        for row in denied_rows
    )
    assert calls == []
    assert SECRET_KEY not in forbidden.text

    admin_id, admin_headers = await _admin_headers(db_session)
    ok = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
        headers=admin_headers,
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["status"] == "ok"
    assert body["template"] == "event_trends"
    assert body["columns"] == ["day", "events", "users"]
    assert body["rows"] == [{"day": "2026-12-01", "events": 12, "users": 7}]
    assert body["row_count"] == 1
    assert body["read_only"] is True
    assert body["aggregate_only"] is True
    assert "sql" not in body
    assert SECRET_KEY not in ok.text

    assert len(calls) == 1
    upstream = calls[0]
    assert upstream["method"] == "POST"
    assert upstream["url"] == "https://posthog.example.test/api/projects/756020/query/"
    assert upstream["headers"]["Authorization"] == f"Bearer {SECRET_KEY}"
    assert upstream["json"]["query"]["kind"] == "HogQLQuery"
    assert "FROM events" in upstream["json"]["query"]["query"]
    assert SECRET_KEY not in json.dumps(upstream["json"])

    expected_hash = hashlib.sha256(
        json.dumps(
            {"days": 30, "event": "compilation_tracked"},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    rows = await _audit_rows(db_session, admin_id)
    success = next(row for row in rows if row["action"] == "admin.hogql.query")
    assert success["target_type"] == "hogql_template"
    assert success["target_id"] == "event_trends"
    metadata = success["event_metadata"]
    assert metadata["template"] == "event_trends"
    assert metadata["params_hash"] == expected_hash
    assert metadata["outcome"] == "ok"
    assert metadata["row_count"] == 1
    serialized_audit = json.dumps(rows, default=str)
    assert SECRET_KEY not in serialized_audit
    assert "SELECT" not in serialized_audit
    assert "compilation_tracked" not in serialized_audit


@pytest.mark.asyncio
async def test_unknown_template_extra_fields_and_injection_attempts_rejected(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    calls = _mock_posthog(monkeypatch, payload={"columns": [], "results": []})
    admin_id, headers = await _admin_headers(db_session)

    unknown = await client.post(
        "/admin/analytics/hogql",
        json={"template": "raw_sql", "params": {"query": "SELECT 1"}},
        headers=headers,
    )
    assert unknown.status_code == 422
    assert unknown.json()["detail"]["code"] == "unknown_template"

    raw_field = await client.post(
        "/admin/analytics/hogql",
        json={
            "template": "event_trends",
            "params": {"days": 30, "event": "compilation_tracked"},
            "query": "DELETE FROM events",
        },
        headers=headers,
    )
    assert raw_field.status_code == 422

    extra_param = await client.post(
        "/admin/analytics/hogql",
        json={
            "template": "event_trends",
            "params": {"days": 30, "event": "compilation_tracked", "sql": "DROP TABLE events"},
        },
        headers=headers,
    )
    assert extra_param.status_code == 422
    assert extra_param.json()["detail"]["code"] == "invalid_query"

    injection = await client.post(
        "/admin/analytics/hogql",
        json={
            "template": "event_trends",
            "params": {"days": 30, "event": "compilation_tracked; DROP TABLE events"},
        },
        headers=headers,
    )
    assert injection.status_code == 422
    assert injection.json()["detail"]["code"] == "invalid_query"

    bad_days = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": "30; DROP TABLE events"}},
        headers=headers,
    )
    assert bad_days.status_code == 422

    for template, params in (
        ("event_trends", {"days": 0}),
        ("event_trends", {"days": 91}),
        ("event_trends", {"days": True}),
        ("weekly_retention", {"weeks": 4}),
        ("weekly_retention", {"weeks": 13}),
        ("weekly_retention", {"event": "not-allowlisted"}),
        ("activation_funnel", {"days": 30, "extra": 1}),
    ):
        response = await client.post(
            "/admin/analytics/hogql",
            json={"template": template, "params": params},
            headers=headers,
        )
        assert response.status_code == 422, (template, params, response.text)

    assert calls == []
    rows = await _audit_rows(db_session, admin_id)
    assert any(row["action"] == "admin.hogql.query.denied" for row in rows)
    assert all(SECRET_KEY not in json.dumps(row, default=str) for row in rows)
    assert all("DROP TABLE" not in json.dumps(row, default=str) for row in rows)


def test_sql_safety_guard_rejects_writes_ddl_multi_statement_pii_and_unbounded():
    for template_id, params in (
        ("activation_funnel", {"days": 30}),
        ("event_trends", {"days": 30, "event": "compilation_tracked"}),
        ("weekly_retention", {"weeks": 8, "event": "compilation_tracked"}),
        ("replay_health", {"days": 30}),
        ("replay_errors", {"days": 30}),
    ):
        validated = hogql.validate_query_request(template_id, params)
        hogql.assert_safe_hogql(validated.sql)
        assert validated.sql.lstrip().upper().startswith("SELECT")
        assert ";" not in validated.sql
        assert validated.params_hash == hogql.canonical_params_hash(validated.params)

    rejected = [
        "DELETE FROM events",
        "DROP TABLE events",
        "UPDATE events SET event = 'x'",
        "INSERT INTO events (event) VALUES ('x')",
        "SELECT count() FROM events; DROP TABLE events",
        "SELECT email FROM events LIMIT 1",
        "SELECT name FROM events LIMIT 1",
        "SELECT count() FROM persons LIMIT 1",
        "SELECT * FROM events LIMIT 1",
        "SELECT count(*) FROM events",
        "SELECT count(*) FROM events LIMIT 500",
        "SELECT distinct_id FROM events LIMIT 1",
        "SELECT count(*) FROM events -- comment\nLIMIT 1",
        "WITH x AS (SELECT 1) SELECT * FROM x LIMIT 1",
    ]
    for sql in rejected:
        with pytest.raises(hogql.UnsafeHogQLQuery):
            hogql.assert_safe_hogql(sql)


@pytest.mark.asyncio
async def test_timeout_row_cap_and_response_cap(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    _, headers = await _admin_headers(db_session)

    monkeypatch.setattr(settings, "POSTHOG_QUERY_TIMEOUT_SECONDS", 0.05)
    _mock_posthog(
        monkeypatch,
        payload={"columns": ["day", "events", "users"], "results": []},
        delay=1.0,
    )
    timeout = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert timeout.status_code == 504, timeout.text
    assert timeout.json()["detail"]["code"] == "upstream_timeout"
    assert SECRET_KEY not in timeout.text
    assert "posthog.example.test" not in timeout.text

    monkeypatch.setattr(settings, "POSTHOG_QUERY_TIMEOUT_SECONDS", 2.0)
    many_rows = [
        [f"2026-11-{(index % 28) + 1:02d}", 10 + index, 6 + (index % 3)]
        for index in range(120)
    ]
    _mock_posthog(
        monkeypatch,
        payload={"columns": ["day", "events", "users"], "results": many_rows},
    )
    row_capped = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 90, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert row_capped.status_code == 200, row_capped.text
    body = row_capped.json()
    assert body["truncated"] is True
    assert body["limit"] == 90
    assert body["row_count"] == 90
    assert len(body["rows"]) == 90

    monkeypatch.setattr(settings, "POSTHOG_QUERY_MAX_RESPONSE_BYTES", 256)
    _mock_posthog(monkeypatch, body=b"{" + b"x" * 500 + b"}")
    too_large = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert too_large.status_code == 502, too_large.text
    assert too_large.json()["detail"]["code"] == "response_too_large"
    assert SECRET_KEY not in too_large.text
    assert "x" * 50 not in too_large.text


@pytest.mark.asyncio
async def test_per_actor_rate_limit_returns_429(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "ADMIN_HOGQL_RATE_LIMIT_PER_MINUTE", 1)
    _mock_posthog(
        monkeypatch,
        payload={"columns": ["day", "events", "users"], "results": [["2026-12-01", 9, 6]]},
    )
    actor_id, headers = await _admin_headers(db_session)

    first = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert first.status_code == 200, first.text

    second = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert second.status_code == 429, second.text
    assert second.json()["detail"]["code"] == "rate_limited"
    assert int(second.headers["Retry-After"]) >= 1
    assert SECRET_KEY not in second.text

    _, other_headers = await _admin_headers(db_session)
    other = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
        headers=other_headers,
    )
    assert other.status_code == 200, other.text

    rows = await _audit_rows(db_session, actor_id)
    assert any(row["action"] == "admin.hogql.query.denied" and row["reason"] == "rate_limited" for row in rows)


@pytest.mark.asyncio
async def test_missing_personal_key_returns_safe_503_without_upstream_call(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    calls = _mock_posthog(monkeypatch, payload={"columns": [], "results": []})
    monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", "")
    actor_id, headers = await _admin_headers(db_session)

    response = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "not_configured"
    assert detail["status"] == "not_configured"
    assert "not configured" in detail["message"].lower()
    assert calls == []
    assert SECRET_KEY not in response.text
    assert "phx_" not in response.text

    rows = await _audit_rows(db_session, actor_id)
    assert any(row["action"] == "admin.hogql.query.denied" and row["reason"] == "not_configured" for row in rows)
    assert "not configured" not in json.dumps(rows, default=str).lower()


@pytest.mark.asyncio
async def test_personal_key_is_redacted_from_response_logs_and_upstream_errors(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    monkeypatch.setattr(settings, "POSTHOG_PERSONAL_API_KEY", SECRET_KEY)
    assert SECRET_KEY not in repr(settings)
    actor_id, headers = await _admin_headers(db_session)
    caplog.clear()
    caplog.set_level(logging.DEBUG)

    upstream_body = json.dumps({"detail": f"upstream echoes bearer {SECRET_KEY} and raw sql"})
    _mock_posthog(monkeypatch, status_code=500, body=upstream_body)
    failed = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert failed.status_code == 502, failed.text
    assert failed.json()["detail"]["code"] == "upstream_error"
    assert SECRET_KEY not in failed.text
    assert "upstream echoes" not in failed.text
    assert "raw sql" not in failed.text
    assert SECRET_KEY not in caplog.text

    # A successful upstream payload with unexpected columns/secret-looking data
    # is projected through the fixed columns and cannot leak it either.
    monkeypatch.setattr(settings, "ADMIN_HOGQL_RATE_LIMIT_PER_MINUTE", 20)
    _mock_posthog(
        monkeypatch,
        payload={
            "columns": ["day", "events", "users", "email", "secret"],
            "results": [
                [
                    "2026-12-01",
                    12,
                    7,
                    "person@example.com",
                    SECRET_KEY,
                ]
            ],
        },
    )
    ok = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert ok.status_code == 200, ok.text
    assert SECRET_KEY not in ok.text
    assert "person@example.com" not in ok.text
    assert "email" not in ok.text
    assert SECRET_KEY not in caplog.text

    rows = await _audit_rows(db_session, actor_id)
    serialized = json.dumps(rows, default=str)
    assert SECRET_KEY not in serialized
    assert "upstream echoes" not in serialized
    assert "SELECT" not in serialized
    assert any(row["action"] == "admin.hogql.query.failed" for row in rows)


@pytest.mark.asyncio
async def test_templates_suppress_small_cohorts_and_return_no_pii(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    _, headers = await _admin_headers(db_session)

    # Funnel: counts 1-4 suppressed, zero and >=5 kept. Column names match
    # the SQL aliases emitted by the static template.
    _mock_posthog(
        monkeypatch,
        payload={
            "columns": [
                "signup",
                "first_resume",
                "first_compile",
                "first_export",
                "first_optimize",
                "first_paid",
            ],
            "results": [[0, 3, 12, 4, 7, 5]],
        },
    )
    funnel = await client.post(
        "/admin/analytics/hogql",
        json={"template": "activation_funnel", "params": {"days": 30}},
        headers=headers,
    )
    assert funnel.status_code == 200, funnel.text
    funnel_rows = {row["step"]: row for row in funnel.json()["rows"]}
    assert funnel_rows["signup"]["count"] == 0
    assert funnel_rows["first_resume"]["count"] is None
    assert funnel_rows["first_resume"]["suppressed"] is True
    assert funnel_rows["first_compile"]["count"] == 12
    assert funnel_rows["first_export"]["suppressed"] is True
    assert funnel_rows["first_paid"]["count"] == 5
    assert funnel.json()["suppressed_count"] >= 2

    # Trends: small day rows dropped; replay metadata and errors aggregated.
    _mock_posthog(
        monkeypatch,
        payload={
            "columns": ["day", "events", "users"],
            "results": [
                ["2026-12-02", 9, 6],
                ["2026-12-01", 10, 4],
                ["2026-11-30", 3, 3],
            ],
        },
    )
    trends = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert trends.status_code == 200, trends.text
    assert trends.json()["rows"] == [{"day": "2026-12-02", "events": 9, "users": 6}]
    assert trends.json()["suppressed_rows"] == 2
    assert "compilation_tracked" not in json.dumps(trends.json()["rows"])

    _mock_posthog(
        monkeypatch,
        payload={
            "columns": ["day", "replays", "users", "active_ms", "console_errors", "clicks", "keypresses"],
            "results": [
                ["2026-12-02", 8, 6, 120000, 2, 30, 10],
                ["2026-12-01", 2, 2, 1000, 1, 2, 1],
            ],
        },
    )
    replay_health = await client.post(
        "/admin/analytics/hogql",
        json={"template": "replay_health", "params": {"days": 30}},
        headers=headers,
    )
    assert replay_health.status_code == 200, replay_health.text
    assert replay_health.json()["rows"] == [
        {
            "day": "2026-12-02",
            "replays": 8,
            "users": 6,
            "active_ms": 120000,
            "console_errors": 2,
            "clicks": 30,
            "keypresses": 10,
        }
    ]

    _mock_posthog(
        monkeypatch,
        payload={
            "columns": ["day", "errors", "users"],
            "results": [["2026-12-02", 6, 5], ["2026-12-01", 4, 2]],
        },
    )
    replay_errors = await client.post(
        "/admin/analytics/hogql",
        json={"template": "replay_errors", "params": {"days": 30}},
        headers=headers,
    )
    assert replay_errors.status_code == 200, replay_errors.text
    assert replay_errors.json()["rows"] == [{"day": "2026-12-02", "errors": 6, "users": 5}]

    # Retention: small cohorts dropped; small retained cells suppressed; mature
    # cohort rows include eligibility columns.
    _mock_posthog(
        monkeypatch,
        payload={
            "columns": [
                "cohort_week",
                "cohort_users",
                "retained_week_1",
                "retained_week_4",
                "week_1_eligible",
                "week_4_eligible",
            ],
            "results": [
                ["2026-11-23", 10, 3, 5, 1, 1],
                ["2026-11-16", 4, 4, 2, 1, 1],
            ],
        },
    )
    retention = await client.post(
        "/admin/analytics/hogql",
        json={"template": "weekly_retention", "params": {"weeks": 8, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert retention.status_code == 200, retention.text
    retention_rows = retention.json()["rows"]
    assert len(retention_rows) == 1
    assert retention_rows[0]["cohort_week"] == "2026-11-23"
    assert retention_rows[0]["retained_week_1"] is None
    assert retention_rows[0]["retained_week_1_status"] == "suppressed"
    assert retention_rows[0]["retained_week_4"] == 5
    assert retention.json()["suppressed_cells"] == 1
    assert retention.json()["suppressed_rows"] == 1
    assert retention.json()["suppression"]["primary_suppressed_cells"] == 1
    assert retention.json()["suppression"]["complementary_suppressed_cells"] == 0

POSTHOG_SCHEMA: dict[str, set[str]] = {
    "events": {
        "uuid",
        "event",
        "properties",
        "timestamp",
        "team_id",
        "distinct_id",
        "person_id",
        "created_at",
    },
    "session_replay_events": {
        "session_id",
        "team_id",
        "distinct_id",
        "start_time",
        "end_time",
        "active_milliseconds",
        "console_error_count",
        "click_count",
        "keypress_count",
        "mouse_activity_count",
        "block_url",
        "snapshot_source",
        "is_deleted",
    },
    # Legacy/raw replay table retains min_first_timestamp; the query-facing
    # session_replay_events table does not.
    "raw_session_replay_events": {"min_first_timestamp"},
}

_SQL_TOKENS = {
    "select",
    "from",
    "where",
    "group",
    "by",
    "order",
    "desc",
    "asc",
    "limit",
    "as",
    "and",
    "or",
    "in",
    "interval",
    "day",
    "week",
    "distinct",
    "null",
    "count",
    "countif",
    "sum",
    "min",
    "max",
    "tostring",
    "todate",
    "tostartofweek",
    "tostartofday",
    "now",
    "if",
}


def _sql_columns(sql: str) -> tuple[set[str], set[str]]:
    without_literals = re.sub(r"'(?:[^']|'')*'", " ", sql)
    aliases = {
        match.group(1).lower()
        for match in re.finditer(r"\bAS\s+([a-zA-Z_][a-zA-Z0-9_]*)", without_literals, re.I)
    }
    tables = {
        match.group(1).lower()
        for match in re.finditer(r"\b(?:FROM|JOIN)\s+([a-zA-Z_][a-zA-Z0-9_.]*)", without_literals, re.I)
    }
    tokens = {
        token.lower()
        for token in re.findall(r"\b[a-zA-Z_][a-zA-Z0-9_]*\b", without_literals)
    }
    columns = tokens - _SQL_TOKENS - aliases - tables
    return columns, tables


_ALLOWED_SQL_FUNCTIONS = {
    "count",
    "countif",
    "if",
    "max",
    "min",
    "now",
    "sum",
    "todate",
    "tostartofday",
    "tostartofweek",
    "tostring",
}


def test_template_sql_only_uses_allowed_hogql_functions():
    params_by_template: dict[str, dict[str, Any]] = {
        "activation_funnel": {"days": 30},
        "event_trends": {"days": 30, "event": "compilation_tracked"},
        "weekly_retention": {"weeks": 8, "event": "compilation_tracked"},
        "replay_health": {"days": 30},
        "replay_errors": {"days": 30},
    }
    for template_id, params in params_by_template.items():
        validated = hogql.validate_query_request(template_id, params)
        functions = {
            match.group(1).lower()
            for match in re.finditer(
                r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(",
                validated.sql,
            )
        } - {
            "all",
            "and",
            "as",
            "by",
            "case",
            "else",
            "end",
            "from",
            "group",
            "having",
            "in",
            "join",
            "limit",
            "not",
            "offset",
            "on",
            "or",
            "order",
            "select",
            "then",
            "union",
            "when",
            "where",
        }
        assert functions <= _ALLOWED_SQL_FUNCTIONS, (
            template_id,
            sorted(functions - _ALLOWED_SQL_FUNCTIONS),
        )
        assert "touint8" not in functions


def test_template_sql_columns_exist_in_posthog_schema():
    assert "min_first_timestamp" not in POSTHOG_SCHEMA["session_replay_events"]
    assert "min_first_timestamp" in POSTHOG_SCHEMA["raw_session_replay_events"]
    params_by_template: dict[str, dict[str, Any]] = {
        "activation_funnel": {"days": 30},
        "event_trends": {"days": 30, "event": "compilation_tracked"},
        "weekly_retention": {"weeks": 8, "event": "compilation_tracked"},
        "replay_health": {"days": 30},
        "replay_errors": {"days": 30},
    }
    assert set(params_by_template) == set(hogql.TEMPLATES)
    for template_id, params in params_by_template.items():
        validated = hogql.validate_query_request(template_id, params)
        columns, tables = _sql_columns(validated.sql)
        assert tables, template_id
        assert tables <= set(POSTHOG_SCHEMA), (template_id, tables)
        allowed = set().union(*(POSTHOG_SCHEMA[table] for table in tables))
        assert columns <= allowed, (template_id, sorted(columns - allowed))
        assert "min_first_timestamp" not in columns
        if template_id == "replay_health":
            assert "start_time" in columns


@pytest.mark.parametrize(
    ("template_id", "params", "row"),
    [
        (
            "activation_funnel",
            {"days": 30},
            [6, 6, 6, 6, 6, 6],
        ),
        (
            "event_trends",
            {"days": 30, "event": "compilation_tracked"},
            ["2026-12-01", 10, 6],
        ),
        (
            "weekly_retention",
            {"weeks": 8, "event": "compilation_tracked"},
            ["2026-11-23", 12, 5, 6, 1, 1],
        ),
        (
            "replay_health",
            {"days": 30},
            ["2026-12-01", 6, 6, 120000, 2, 30, 10],
        ),
        (
            "replay_errors",
            {"days": 30},
            ["2026-12-01", 6, 6],
        ),
    ],
)
@pytest.mark.asyncio
async def test_all_five_templates_through_mock_with_schema_columns(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    template_id: str,
    params: dict[str, Any],
    row: list[Any],
):
    template = hogql.TEMPLATES[template_id]
    columns = list(template.upstream_columns or template.columns)
    calls = _mock_posthog(
        monkeypatch,
        payload={"columns": columns, "results": [row]},
    )
    _, headers = await _admin_headers(db_session)
    response = await client.post(
        "/admin/analytics/hogql",
        json={"template": template_id, "params": params},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    assert body["template"] == template_id
    assert len(calls) == 1
    assert "FROM " in calls[0]["json"]["query"]["query"]
    assert body["rows"], body


@pytest.mark.asyncio
async def test_retention_immature_cohorts_are_not_yet_eligible(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    _mock_posthog(
        monkeypatch,
        payload={
            "columns": [
                "cohort_week",
                "cohort_users",
                "retained_week_1",
                "retained_week_4",
                "week_1_eligible",
                "week_4_eligible",
            ],
            "results": [
                ["2026-12-28", 12, 0, 0, 0, 0],
                ["2026-11-23", 12, 5, 6, 1, 1],
            ],
        },
    )
    _, headers = await _admin_headers(db_session)
    response = await client.post(
        "/admin/analytics/hogql",
        json={
            "template": "weekly_retention",
            "params": {"weeks": 8, "event": "compilation_tracked"},
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    rows = response.json()["rows"]
    immature = rows[0]
    assert immature["cohort_week"] == "2026-12-28"
    assert immature["cohort_users"] == 12
    assert immature["retained_week_1"] is None
    assert immature["retained_week_1_status"] == "not_yet_eligible"
    assert immature["retained_week_4"] is None
    assert immature["retained_week_4_status"] == "not_yet_eligible"
    mature = rows[1]
    assert mature["retained_week_1"] == 5
    assert mature["retained_week_1_status"] == "ok"
    assert mature["retained_week_4"] == 6
    assert mature["retained_week_4_status"] == "ok"
    assert response.json()["suppressed_cells"] == 0

    validated = hogql.validate_query_request(
        "weekly_retention", {"weeks": 8, "event": "compilation_tracked"}
    )
    assert "week_1_eligible" in validated.sql
    assert "week_4_eligible" in validated.sql
    assert "toStartOfWeek(now()) - INTERVAL 7 WEEK" in validated.sql


@pytest.mark.asyncio
async def test_retention_complementary_suppression_for_98_of_100(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    _mock_posthog(
        monkeypatch,
        payload={
            "columns": [
                "cohort_week",
                "cohort_users",
                "retained_week_1",
                "retained_week_4",
                "week_1_eligible",
                "week_4_eligible",
            ],
            "results": [["2026-11-23", 100, 98, 5, 1, 1]],
        },
    )
    _, headers = await _admin_headers(db_session)
    response = await client.post(
        "/admin/analytics/hogql",
        json={
            "template": "weekly_retention",
            "params": {"weeks": 8, "event": "compilation_tracked"},
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    row = response.json()["rows"][0]
    assert row["cohort_users"] == 100
    assert row["retained_week_1"] is None
    assert row["retained_week_1_status"] == "suppressed_complementary"
    assert row["retained_week_4"] == 5
    assert row["retained_week_4_status"] == "ok"
    body = response.json()
    assert body["suppressed_cells"] == 1
    assert body["suppression"]["primary_suppressed_cells"] == 0
    assert body["suppression"]["complementary_suppressed_cells"] == 1
    assert "complementary" in body["suppression"]["rule"].lower()


@pytest.mark.asyncio
async def test_retention_complementary_suppression_for_week4_subset(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    _mock_posthog(
        monkeypatch,
        payload={
            "columns": [
                "cohort_week",
                "cohort_users",
                "retained_week_1",
                "retained_week_4",
                "week_1_eligible",
                "week_4_eligible",
            ],
            "results": [["2026-11-23", 60, 50, 48, 1, 1]],
        },
    )
    _, headers = await _admin_headers(db_session)
    response = await client.post(
        "/admin/analytics/hogql",
        json={
            "template": "weekly_retention",
            "params": {"weeks": 8, "event": "compilation_tracked"},
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    row = response.json()["rows"][0]
    assert row["retained_week_1"] == 50
    assert row["retained_week_1_status"] == "ok"
    assert row["retained_week_4"] is None
    assert row["retained_week_4_status"] == "suppressed_complementary"
    body = response.json()
    assert body["suppressed_cells"] == 1
    assert body["suppression"]["complementary_suppressed_cells"] == 1


def test_windows_align_to_day_and_week_boundaries_and_request_extra_row():
    trends = hogql.validate_query_request(
        "event_trends", {"days": 30, "event": "compilation_tracked"}
    )
    assert "toStartOfDay(now()) - INTERVAL 29 DAY" in trends.sql
    assert "LIMIT 91" in trends.sql
    assert "INTERVAL 30 DAY" not in trends.sql

    one_day = hogql.validate_query_request(
        "event_trends", {"days": 1, "event": "compilation_tracked"}
    )
    assert "toStartOfDay(now()) - INTERVAL 0 DAY" in one_day.sql

    replay = hogql.validate_query_request("replay_health", {"days": 30})
    assert "start_time >= toStartOfDay(now()) - INTERVAL 29 DAY" in replay.sql
    assert "LIMIT 91" in replay.sql
    assert "min_first_timestamp" not in replay.sql

    retention = hogql.validate_query_request(
        "weekly_retention", {"weeks": 8, "event": "compilation_tracked"}
    )
    assert "toStartOfWeek(now()) - INTERVAL 7 WEEK" in retention.sql
    assert "LIMIT 13" in retention.sql


@pytest.mark.asyncio
async def test_truncation_detected_with_row_limit_plus_one(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    _, headers = await _admin_headers(db_session)

    def _rows(count: int) -> list[list[Any]]:
        return [
            [(BASE - timedelta(days=index)).strftime("%Y-%m-%d"), 10, 6]
            for index in range(count)
        ]

    _mock_posthog(
        monkeypatch,
        payload={"columns": ["day", "events", "users"], "results": _rows(90)},
    )
    exact = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 90, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert exact.status_code == 200, exact.text
    assert exact.json()["truncated"] is False
    assert exact.json()["row_count"] == 90

    _mock_posthog(
        monkeypatch,
        payload={"columns": ["day", "events", "users"], "results": _rows(91)},
    )
    extra = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 90, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert extra.status_code == 200, extra.text
    assert extra.json()["truncated"] is True
    assert extra.json()["row_count"] == 90
    assert extra.json()["limit"] == 90


@pytest.mark.asyncio
async def test_upstream_missing_columns_or_bad_dates_fail_safe(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    actor_id, headers = await _admin_headers(db_session)
    cases = [
        {"columns": ["day", "events"], "results": [["2026-12-01", 10]]},
        {"columns": ["day", "events", "users"], "results": [["2026-12-01", 10]]},
        {"columns": ["day", "events", "users"], "results": [["12/01/2026", 10, 6]]},
        {"results": [["2026-12-01", 10, 6]]},
        {"columns": [], "results": []},
    ]
    for payload in cases:
        _mock_posthog(monkeypatch, payload=payload)
        response = await client.post(
            "/admin/analytics/hogql",
            json={
                "template": "event_trends",
                "params": {"days": 30, "event": "compilation_tracked"},
            },
            headers=headers,
        )
        assert response.status_code == 502, (payload, response.text)
        assert response.json()["detail"]["code"] == "upstream_error"
        assert SECRET_KEY not in response.text

    rows = await _audit_rows(db_session, actor_id)
    assert any(row["action"] == "admin.hogql.query.failed" for row in rows)


def test_posthog_api_host_requires_https_and_derives_defaults(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "POSTHOG_PROJECT_ID", "756020")
    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "")
    monkeypatch.setattr(settings, "POSTHOG_HOST", "https://us.i.posthog.com")
    assert hogql.posthog_query_target() == "https://us.posthog.com/api/projects/756020/query/"

    monkeypatch.setattr(settings, "POSTHOG_HOST", "https://eu.i.posthog.com")
    assert hogql.posthog_query_target() == "https://eu.posthog.com/api/projects/756020/query/"

    monkeypatch.setattr(settings, "POSTHOG_HOST", "")
    assert hogql.posthog_query_target() == "https://us.posthog.com/api/projects/756020/query/"

    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "http://posthog.example.test")
    assert hogql._api_host() is None
    assert hogql.posthog_query_target() is None

    monkeypatch.setattr(settings, "POSTHOG_API_HOST", "https://posthog.example.test/")
    assert hogql.posthog_query_target() == "https://posthog.example.test/api/projects/756020/query/"

    for rejected in (
        "https://posthog.example.test/path",
        "https://user:pass@posthog.example.test",
        "https://posthog.example.test?x=1",
        "ftp://posthog.example.test",
    ):
        monkeypatch.setattr(settings, "POSTHOG_API_HOST", rejected)
        assert hogql._api_host() is None, rejected


@pytest.mark.asyncio
async def test_malformed_requests_are_audited_after_auth(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    calls = _mock_posthog(monkeypatch, payload={"columns": ["day", "events", "users"], "results": []})
    actor_id, headers = await _admin_headers(db_session)
    cases: list[dict[str, Any]] = [
        {
            "json": {
                "template": "event_trends",
                "params": {"days": 30, "event": "compilation_tracked"},
                "query": "DELETE FROM events",
            }
        },
        {
            "json": {
                "template": "event_trends",
                "params": {"days": 30, "event": "compilation_tracked", "sql": "DROP TABLE events"},
            }
        },
        {"json": {"template": "event_trends", "params": ["days", 30]}},
        {"json": {"template": "a" * 200, "params": {}}},
        {"json": ["event_trends"]},
        {"content": b"{"},
    ]
    for case in cases:
        response = await client.post(
            "/admin/analytics/hogql",
            headers=headers,
            **case,
        )
        assert response.status_code == 422, (case, response.text)
        assert response.json()["detail"]["code"] == "invalid_query"

    rows = await _audit_rows(db_session, actor_id)
    denied = [row for row in rows if row["action"] == "admin.hogql.query.denied"]
    assert len(denied) == len(cases)
    for row in denied:
        assert row["reason"] == "invalid_query"
        assert row["event_metadata"]["code"] == "invalid_query"
    serialized = json.dumps(rows, default=str)
    assert "DELETE FROM events" not in serialized
    assert "DROP TABLE events" not in serialized
    assert SECRET_KEY not in serialized
    assert calls == []


@pytest.mark.asyncio
async def test_non_admin_denial_audit_is_rate_limited(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    calls = _mock_posthog(monkeypatch, payload={"columns": ["day", "events", "users"], "results": []})
    user_id, user_headers = await _create_user(db_session, role="user")
    for _ in range(hogql.DENIAL_AUDIT_LIMIT_PER_MINUTE + 2):
        response = await client.post(
            "/admin/analytics/hogql",
            json={
                "template": "event_trends",
                "params": {"days": 30, "event": "compilation_tracked"},
            },
            headers=user_headers,
        )
        assert response.status_code == 403
    rows = await _audit_rows(db_session, user_id)
    denied = [
        row
        for row in rows
        if row["action"] == "admin.hogql.query.denied" and row["reason"] == "non_admin"
    ]
    assert len(denied) == hogql.DENIAL_AUDIT_LIMIT_PER_MINUTE
    assert calls == []


@pytest.mark.asyncio
async def test_db_transaction_released_before_posthog_call(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    in_transaction_during_stream: list[bool] = []
    _mock_posthog(
        monkeypatch,
        payload={"columns": ["day", "events", "users"], "results": [["2026-12-01", 10, 6]]},
        on_stream=lambda: in_transaction_during_stream.append(db_session.in_transaction()),
    )
    _, headers = await _admin_headers(db_session)
    response = await client.post(
        "/admin/analytics/hogql",
        json={"template": "event_trends", "params": {"days": 30, "event": "compilation_tracked"}},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert in_transaction_during_stream == [False]


def test_funnel_copy_is_labeled_as_independent_milestone_counts():
    template = hogql.TEMPLATES["activation_funnel"]
    assert "independent" in template.label.lower()
    assert "not an ordered funnel" in template.description.lower()
    assert "independent" in template.description.lower()
