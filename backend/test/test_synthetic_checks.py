"""Synthetic production check persistence, ingestion, status and alerts (#2120)."""

from __future__ import annotations

import ast
import importlib.util
import json
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.database import models
from app.services import admin_alert_service
from app.services.synthetic_check_service import (
    EXPECTED_CHECK_KEYS,
    EXPECTED_CHECKS,
    REQUIRED_CHECK_KEYS,
    SYNTHETIC_SIGNATURE_HEADER,
    SYNTHETIC_TIMESTAMP_HEADER,
    configured_synthetic_check_secret,
    sign_synthetic_payload,
    verify_synthetic_signature,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
SECRET = "test-synthetic-check-ingest-secret"


def _load_migration():
    path = BACKEND_DIR / "alembic" / "versions" / "0122_synthetic_checks.py"
    spec = importlib.util.spec_from_file_location("synthetic_checks_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_synthetic_checks_migration_contract_and_append_only_trigger() -> None:
    migration = _load_migration()
    assert migration.revision == "0122_synthetic_checks"
    assert migration.down_revision == "0121_ai_routing_prompt_telemetry"

    calls: list[tuple] = []

    class FakeOp:
        def create_table(self, name, *items, **kwargs):
            calls.append(("create_table", name, items, kwargs))

        def create_index(self, name, table, columns, **kwargs):
            calls.append(("create_index", name, table, columns, kwargs))

        def execute(self, sql):
            calls.append(("execute", str(sql)))

        def drop_index(self, name, table_name=None):
            calls.append(("drop_index", name, table_name))

        def drop_table(self, name):
            calls.append(("drop_table", name))

    migration.op = FakeOp()
    migration.upgrade()
    create = next(call for call in calls if call[0] == "create_table")
    _, table_name, items, _ = create
    assert table_name == "synthetic_check_results"
    columns = {
        item.name: item
        for item in items
        if hasattr(item, "name") and hasattr(item, "type")
    }
    assert set(columns) == {
        "id",
        "run_key",
        "tool",
        "environment",
        "check_key",
        "required",
        "status",
        "latency_ms",
        "observed_at",
        "failure_code",
        "failure_summary",
        "created_at",
    }
    assert columns["run_key"].type.length == 120 and columns["run_key"].nullable is False
    assert columns["tool"].type.length == 64
    assert columns["environment"].type.length == 32
    assert columns["check_key"].type.length == 96
    assert columns["status"].type.length == 16
    assert columns["latency_ms"].nullable is True
    assert columns["observed_at"].type.timezone is True
    assert columns["observed_at"].nullable is False
    assert columns["failure_code"].type.length == 120
    assert columns["failure_code"].nullable is True
    assert columns["failure_summary"].type.length == 240
    assert columns["failure_summary"].nullable is True
    assert columns["created_at"].type.timezone is True
    assert columns["created_at"].server_default.arg.text == "now()"
    assert str(columns["id"].type) == "UUID"

    constraint_names = {
        item.name
        for item in items
        if getattr(item, "name", None) is not None and not hasattr(item, "type")
    }
    assert {
        "ck_synthetic_check_results_tool",
        "ck_synthetic_check_results_environment",
        "ck_synthetic_check_results_check_key",
        "ck_synthetic_check_results_status",
        "ck_synthetic_check_results_latency_ms",
        "ck_synthetic_check_results_failure_code",
        "ck_synthetic_check_results_failure_summary",
        "uq_synthetic_check_results_run_check",
    } <= constraint_names
    index_calls = {
        call[1]: call[3] for call in calls if call[0] == "create_index"
    }
    assert index_calls["idx_synthetic_check_results_run_key"] == ["run_key"]
    check_index = index_calls["idx_synthetic_check_results_check_observed"]
    assert check_index[0] == "check_key"
    assert str(check_index[1]) == "observed_at DESC"
    executed = "\n".join(call[1] for call in calls if call[0] == "execute")
    assert "BEFORE UPDATE OR DELETE ON synthetic_check_results" in executed
    assert "synthetic_check_results is append-only" in executed
    assert "CREATE FUNCTION latexy_synthetic_check_results_append_only()" in executed

    calls.clear()
    migration.downgrade()
    assert ("drop_table", "synthetic_check_results") in calls
    assert any(
        call[0] == "execute"
        and "DROP TRIGGER IF EXISTS synthetic_check_results_append_only" in call[1]
        for call in calls
    )
    assert any(
        call[0] == "execute"
        and "DROP FUNCTION IF EXISTS latexy_synthetic_check_results_append_only()" in call[1]
        for call in calls
    )


_DDL = """
CREATE TABLE IF NOT EXISTS synthetic_check_results (
    id uuid PRIMARY KEY,
    run_key varchar(120) NOT NULL,
    tool varchar(64) NOT NULL,
    environment varchar(32) NOT NULL,
    check_key varchar(96) NOT NULL,
    required boolean NOT NULL,
    status varchar(16) NOT NULL,
    latency_ms integer,
    observed_at timestamptz NOT NULL,
    failure_code varchar(120),
    failure_summary varchar(240),
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_synthetic_check_results_tool CHECK (tool IN ('production-launch-smoke')),
    CONSTRAINT ck_synthetic_check_results_environment CHECK (environment IN ('production')),
    CONSTRAINT ck_synthetic_check_results_check_key CHECK (check_key ~ '^[a-z][a-z0-9._-]{1,95}$'),
    CONSTRAINT ck_synthetic_check_results_status CHECK (status IN ('passed', 'failed', 'skipped')),
    CONSTRAINT ck_synthetic_check_results_latency_ms CHECK (latency_ms IS NULL OR (latency_ms >= 0 AND latency_ms <= 3600000)),
    CONSTRAINT ck_synthetic_check_results_failure_code CHECK (failure_code IS NULL OR (char_length(failure_code) <= 120 AND failure_code ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$')),
    CONSTRAINT ck_synthetic_check_results_failure_summary CHECK (failure_summary IS NULL OR (char_length(btrim(failure_summary)) BETWEEN 1 AND 240 AND failure_summary !~ '[[:cntrl:]]')),
    CONSTRAINT uq_synthetic_check_results_run_check UNIQUE (run_key, check_key)
)
"""


@pytest.fixture
async def synthetic_table(db_session: AsyncSession):
    """Ensure the 0122 table exists locally even before parents are merged."""
    exists = await db_session.scalar(
        text("SELECT to_regclass('public.synthetic_check_results')")
    )
    if exists is None:
        await db_session.execute(text(_DDL))
    await db_session.execute(
        text(
            """
            CREATE OR REPLACE FUNCTION latexy_synthetic_check_results_append_only()
            RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'synthetic_check_results is append-only';
            END;
            $$ LANGUAGE plpgsql
            """
        )
    )
    await db_session.execute(
        text(
            "DROP TRIGGER IF EXISTS synthetic_check_results_append_only "
            "ON synthetic_check_results"
        )
    )
    await db_session.execute(
        text(
            """
            CREATE TRIGGER synthetic_check_results_append_only
            BEFORE UPDATE OR DELETE ON synthetic_check_results
            FOR EACH ROW EXECUTE FUNCTION latexy_synthetic_check_results_append_only()
            """
        )
    )
    await db_session.execute(
        text(
            "CREATE INDEX IF NOT EXISTS idx_synthetic_check_results_run_key "
            "ON synthetic_check_results (run_key)"
        )
    )
    await db_session.commit()
    await db_session.execute(text("TRUNCATE TABLE synthetic_check_results"))
    await db_session.commit()
    yield
    await db_session.execute(text("TRUNCATE TABLE synthetic_check_results"))
    await db_session.commit()


async def _create_user(db: AsyncSession, *, role: str = "user") -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, 'Synthetic Test User', :role, true, 'free', 'active', false)"
        ),
        {
            "id": user_id,
            "email": f"test_synth_{user_id.replace('-', '')}@example.com",
            "role": role,
        },
    )
    await db.commit()
    return user_id


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_synth_{uuid.uuid4().hex}"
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
    return {"Authorization": f"Bearer {token}"}


async def _headers(db: AsyncSession, role: str = "admin") -> dict[str, str]:
    return await _session_headers(db, await _create_user(db, role=role))


def _iso(value: datetime | None = None) -> str:
    current = value or datetime.now(timezone.utc)
    return current.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _check(
    check_key: str = "backend.health",
    *,
    required: bool | None = None,
    status: str = "passed",
    latency_ms: int | None = 120,
    observed_at: str | None = None,
    failure_code: str | None = None,
    failure_summary: str | None = None,
) -> dict:
    if required is None:
        required = check_key in REQUIRED_CHECK_KEYS
    return {
        "check_key": check_key,
        "required": required,
        "status": status,
        "latency_ms": latency_ms,
        "observed_at": observed_at or _iso(),
        "failure_code": failure_code,
        "failure_summary": failure_summary,
    }


def _payload(run_key: str | None = None, checks: list[dict] | None = None, **extra):
    body = {
        "run_key": run_key or f"test-run-{uuid.uuid4().hex}",
        "tool": "production-launch-smoke",
        "environment": "production",
        "checks": checks or [_check()],
    }
    body.update(extra)
    return body


def _signed(
    payload: dict | bytes,
    *,
    secret: str = SECRET,
    timestamp: int | None = None,
    signature: str | None = None,
) -> tuple[bytes, dict[str, str]]:
    raw = (
        payload
        if isinstance(payload, bytes)
        else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    )
    signed_at = int(time.time()) if timestamp is None else timestamp
    sig = (
        signature
        if signature is not None
        else sign_synthetic_payload(secret, signed_at, raw)
    )
    return raw, {
        "content-type": "application/json",
        SYNTHETIC_TIMESTAMP_HEADER: str(signed_at),
        SYNTHETIC_SIGNATURE_HEADER: sig,
    }


def _configure_ingest(monkeypatch) -> None:
    monkeypatch.setattr(settings, "SYNTHETIC_CHECK_INGEST_SECRET", SECRET)
    monkeypatch.setattr(settings, "SYNTHETIC_CHECK_SIGNATURE_TOLERANCE_SECONDS", 300)


async def test_table_trigger_rejects_update_and_delete(
    synthetic_table, db_session: AsyncSession
) -> None:
    row = models.SyntheticCheckResult(
        run_key="trigger-run",
        tool="production-launch-smoke",
        environment="production",
        check_key="backend.health",
        required=True,
        status="passed",
        latency_ms=10,
        observed_at=datetime.now(timezone.utc),
    )
    db_session.add(row)
    await db_session.commit()

    with pytest.raises(DBAPIError):
        await db_session.execute(
            text("UPDATE synthetic_check_results SET status = 'failed' WHERE run_key = 'trigger-run'")
        )
    await db_session.rollback()
    with pytest.raises(DBAPIError):
        await db_session.execute(
            text("DELETE FROM synthetic_check_results WHERE run_key = 'trigger-run'")
        )
    await db_session.rollback()
    count = (
        await db_session.execute(
            text("SELECT count(*) FROM synthetic_check_results WHERE run_key = 'trigger-run'")
        )
    ).scalar()
    assert count == 1
    status = (
        await db_session.execute(
            text("SELECT status FROM synthetic_check_results WHERE run_key = 'trigger-run'")
        )
    ).scalar()
    assert status == "passed"


def test_signature_helper_rejects_non_ascii_and_uppercase_hex() -> None:
    body = b"{}"
    timestamp = str(int(time.time()))
    signature = sign_synthetic_payload(SECRET, timestamp, body)
    assert verify_synthetic_signature(
        body, timestamp=timestamp, signature=signature, secret=SECRET
    )
    assert not verify_synthetic_signature(
        body, timestamp=timestamp, signature=signature.upper(), secret=SECRET
    )
    assert not verify_synthetic_signature(
        body, timestamp=timestamp, signature="é" * 64, secret=SECRET
    )
    assert not verify_synthetic_signature(
        body, timestamp="１２３", signature=signature, secret=SECRET
    )
    assert not verify_synthetic_signature(
        body, timestamp=timestamp, signature=signature, secret=""
    )
    assert not verify_synthetic_signature(
        body,
        timestamp=str(int(time.time()) - 1000),
        signature=sign_synthetic_payload(
            SECRET, str(int(time.time()) - 1000), body
        ),
        secret=SECRET,
        tolerance_seconds=300,
    )


async def test_ingest_unconfigured_secret_fails_closed(
    monkeypatch, synthetic_table, client: AsyncClient, db_session: AsyncSession
):
    monkeypatch.setattr(settings, "SYNTHETIC_CHECK_INGEST_SECRET", "")
    raw, headers = _signed(_payload())
    response = await client.post(
        "/internal/synthetic-runs", content=raw, headers=headers
    )
    assert response.status_code == 503
    assert "not configured" in response.json()["detail"]
    assert (await db_session.execute(text("SELECT count(*) FROM synthetic_check_results"))).scalar() == 0


async def test_ingest_signature_invalid_nonascii_replay_and_malformed_body(
    monkeypatch, synthetic_table, client: AsyncClient, db_session: AsyncSession
):
    _configure_ingest(monkeypatch)
    payload = _payload()
    raw = json.dumps(payload, separators=(",", ":")).encode()
    valid_headers = _signed(payload)[1]

    missing = await client.post(
        "/internal/synthetic-runs", content=raw, headers={"content-type": "application/json"}
    )
    assert missing.status_code == 401

    invalid_sig = await client.post(
        "/internal/synthetic-runs",
        content=raw,
        headers={**valid_headers, SYNTHETIC_SIGNATURE_HEADER: "0" * 64},
    )
    assert invalid_sig.status_code == 401

    uppercase = await client.post(
        "/internal/synthetic-runs",
        content=raw,
        headers={
            **valid_headers,
            SYNTHETIC_SIGNATURE_HEADER: valid_headers[SYNTHETIC_SIGNATURE_HEADER].upper(),
        },
    )
    assert uppercase.status_code == 401

    # Non-ASCII headers are rejected by the helper before compare_digest; build
    # the Request directly because httpx refuses to send non-ASCII headers.
    from fastapi import HTTPException
    from starlette.requests import Request

    from app.api.synthetic_check_routes import ingest_synthetic_run_route

    async def _receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    for header_name, header_value in (
        (SYNTHETIC_SIGNATURE_HEADER, "é" * 64),
        (SYNTHETIC_TIMESTAMP_HEADER, "１２３"),
    ):
        scope_headers = [
            (b"content-type", b"application/json"),
            (header_name.encode("ascii"), header_value.encode("utf-8")),
        ]
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/internal/synthetic-runs",
                "query_string": b"",
                "headers": scope_headers,
            },
            _receive,
        )
        with pytest.raises(HTTPException) as exc_info:
            await ingest_synthetic_run_route(request, db_session)
        assert exc_info.value.status_code == 401

    old_raw, old_headers = _signed(payload, timestamp=int(time.time()) - 1000)
    replay = await client.post(
        "/internal/synthetic-runs", content=old_raw, headers=old_headers
    )
    assert replay.status_code == 401

    invalid_utf8 = b"\xff\xfe\xfd"
    bad_raw, bad_headers = _signed(invalid_utf8)
    malformed = await client.post(
        "/internal/synthetic-runs", content=bad_raw, headers=bad_headers
    )
    assert malformed.status_code == 422
    assert "synthetic_check_results" not in malformed.text
    assert (await db_session.execute(text("SELECT count(*) FROM synthetic_check_results"))).scalar() == 0


async def test_ingest_persists_passed_failed_skipped_rows(
    monkeypatch, synthetic_table, client: AsyncClient, db_session: AsyncSession
):
    _configure_ingest(monkeypatch)
    payload = _payload(
        run_key="test-run-mixed",
        checks=[
            _check("backend.health", status="passed", latency_ms=88),
            _check(
                "backend.readyz",
                status="failed",
                latency_ms=250,
                failure_code="http_error",
                failure_summary="HTTP 503 (expected 200)",
            ),
            _check("optional.guest-compile", status="skipped", latency_ms=None),
        ],
    )
    raw, headers = _signed(payload)
    response = await client.post(
        "/internal/synthetic-runs", content=raw, headers=headers
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "recorded"
    assert body["run_key"] == "test-run-mixed"
    assert body["tool"] == "production-launch-smoke"
    assert body["environment"] == "production"
    assert body["inserted"] == 3
    assert body["existing"] == 0
    assert body["checks_received"] == 3
    assert body["checks_unique"] == 3
    assert body["duplicates_deduped"] == 0

    rows = (
        await db_session.execute(
            select(models.SyntheticCheckResult).order_by(
                models.SyntheticCheckResult.check_key
            )
        )
    ).scalars().all()
    assert len(rows) == 3
    by_key = {row.check_key: row for row in rows}
    assert by_key["backend.readyz"].status == "failed"
    assert by_key["backend.readyz"].failure_code == "http_error"
    assert by_key["backend.readyz"].failure_summary == "HTTP 503 (expected 200)"
    assert by_key["backend.readyz"].latency_ms == 250
    assert by_key["optional.guest-compile"].required is False
    assert by_key["optional.guest-compile"].status == "skipped"
    assert by_key["optional.guest-compile"].latency_ms is None


async def test_ingest_idempotent_and_partial_duplicates_and_intra_payload_dedupe(
    monkeypatch, synthetic_table, client: AsyncClient, db_session: AsyncSession
):
    _configure_ingest(monkeypatch)
    first = _payload(
        run_key="test-run-idempotent",
        checks=[_check("backend.health"), _check("backend.readyz")],
    )
    raw, headers = _signed(first)
    one = await client.post("/internal/synthetic-runs", content=raw, headers=headers)
    assert one.status_code == 200
    assert one.json()["inserted"] == 2
    assert one.json()["existing"] == 0

    repeat = await client.post("/internal/synthetic-runs", content=raw, headers=headers)
    assert repeat.status_code == 200
    assert repeat.json()["status"] == "unchanged"
    assert repeat.json()["inserted"] == 0
    assert repeat.json()["existing"] == 2

    partial = _payload(
        run_key="test-run-idempotent",
        checks=[
            _check("backend.readyz", status="failed", failure_code="check_failed"),
            _check("backend.jobs-health"),
        ],
    )
    partial_raw, partial_headers = _signed(partial)
    mixed = await client.post(
        "/internal/synthetic-runs", content=partial_raw, headers=partial_headers
    )
    assert mixed.status_code == 200
    assert mixed.json()["status"] == "partial"
    assert mixed.json()["inserted"] == 1
    assert mixed.json()["existing"] == 1
    # The original readyz row was not rewritten by the duplicate request.
    stored = (
        await db_session.execute(
            select(models.SyntheticCheckResult).where(
                models.SyntheticCheckResult.run_key == "test-run-idempotent",
                models.SyntheticCheckResult.check_key == "backend.readyz",
            )
        )
    ).scalar_one()
    assert stored.status == "passed"

    duplicate_payload = _payload(
        run_key="test-run-intra-dupe",
        checks=[
            _check("backend.health", status="passed", latency_ms=5),
            _check("backend.health", status="failed", failure_code="check_failed"),
        ],
    )
    duplicate_raw, duplicate_headers = _signed(duplicate_payload)
    deduped = await client.post(
        "/internal/synthetic-runs", content=duplicate_raw, headers=duplicate_headers
    )
    assert deduped.status_code == 200
    assert deduped.json()["checks_received"] == 2
    assert deduped.json()["checks_unique"] == 1
    assert deduped.json()["duplicates_deduped"] == 1
    assert deduped.json()["inserted"] == 1
    assert deduped.json()["existing"] == 0
    row = (
        await db_session.execute(
            select(models.SyntheticCheckResult).where(
                models.SyntheticCheckResult.run_key == "test-run-intra-dupe"
            )
        )
    ).scalar_one()
    assert row.status == "passed"
    assert row.latency_ms == 5


@pytest.mark.parametrize(
    "mutate",
    [
        lambda payload: payload.update({"tool": "other-tool"}),
        lambda payload: payload.update({"environment": "staging"}),
        lambda payload: payload.update({"url": "https://evil.example/config"}),
        lambda payload: payload.update({"config": {"key": "value"}}),
        lambda payload: payload["checks"][0].update({"url": "https://evil.example"}),
        lambda payload: payload["checks"][0].update({"error": "stack trace"}),
        lambda payload: payload["checks"][0].update({"check_key": "evil.check"}),
        lambda payload: payload["checks"][0].update({"required": False}),
        lambda payload: payload.update({"checks": []}),
        lambda payload: payload.update(
            {"checks": [_check("backend.health")] * 101}
        ),
    ],
)
async def test_ingest_rejects_non_allowlisted_payloads(
    monkeypatch,
    synthetic_table,
    client: AsyncClient,
    db_session: AsyncSession,
    mutate,
):
    _configure_ingest(monkeypatch)
    payload = _payload()
    mutate(payload)
    raw, headers = _signed(payload)
    response = await client.post(
        "/internal/synthetic-runs", content=raw, headers=headers
    )
    assert response.status_code == 422
    assert (await db_session.execute(text("SELECT count(*) FROM synthetic_check_results"))).scalar() == 0


@pytest.mark.parametrize(
    "failure_code,failure_summary",
    [
        ("http_error", "visit https://evil.example/secret"),
        ("http_error", "mail user@example.com for help"),
        ("http_error", "Bearer abcdefghijklmnop"),
        ("http_error", "<script>alert(1)</script>"),
        ("http_error", r"\frac{1}{2}"),
        ("http_error", "line1\nline2"),
        ("http_error", "caf\u00e9 failure"),
        ("http_error", "secret_token=abcdef"),
        ("http_error", "summary " + "x" * 240),
        ("https://evil.example", None),
        ("user@example.com", None),
        ("bad token", None),
        ("bad\ncode", None),
    ],
)
async def test_ingest_rejects_sensitive_or_unbounded_failure_fields(
    monkeypatch,
    synthetic_table,
    client: AsyncClient,
    db_session: AsyncSession,
    failure_code,
    failure_summary,
):
    _configure_ingest(monkeypatch)
    payload = _payload(
        checks=[
            _check(
                "backend.health",
                status="failed",
                failure_code=failure_code,
                failure_summary=failure_summary,
            )
        ]
    )
    raw, headers = _signed(payload)
    response = await client.post(
        "/internal/synthetic-runs", content=raw, headers=headers
    )
    assert response.status_code == 422
    assert "evil.example" not in response.text
    assert "user@example.com" not in response.text
    assert "abcdef" not in response.text
    assert (await db_session.execute(text("SELECT count(*) FROM synthetic_check_results"))).scalar() == 0


async def test_read_api_requires_admin_and_exposes_missing_catalog(
    synthetic_table, client: AsyncClient, db_session: AsyncSession
):
    unauthenticated = await client.get("/admin/synthetic-checks")
    assert unauthenticated.status_code == 401

    user_headers = await _headers(db_session, "user")
    forbidden_user = await client.get(
        "/admin/synthetic-checks", headers=user_headers
    )
    assert forbidden_user.status_code == 403

    support_headers = await _headers(db_session, "support")
    forbidden_support = await client.get(
        "/admin/synthetic-checks", headers=support_headers
    )
    assert forbidden_support.status_code == 403

    admin_headers = await _headers(db_session, "admin")
    response = await client.get(
        "/admin/synthetic-checks", headers=admin_headers
    )
    assert response.status_code == 200
    body = response.json()
    assert body["environment"] == "production"
    assert body["read_only"] is True
    assert body["generated_at"].endswith("Z")
    assert body["stale_after_seconds"] == settings.SYNTHETIC_STALE_AFTER_SECONDS
    assert body["policy"]["stale_after_seconds"] == settings.SYNTHETIC_STALE_AFTER_SECONDS
    assert body["policy"]["minimum_expected_checks"] == len(EXPECTED_CHECKS)
    assert body["policy"]["history_limit"] == 20
    assert body["catalog"]["required"] == len(REQUIRED_CHECK_KEYS)
    assert set(body["catalog"]["check_keys"]) == set(EXPECTED_CHECK_KEYS)
    assert len(body["checks"]) == len(EXPECTED_CHECKS)
    assert {check["check_key"] for check in body["checks"]} == set(EXPECTED_CHECK_KEYS)
    for check in body["checks"]:
        assert check["status"] == "never_run"
        assert check["missing"] is True
        assert check["stale"] is False
        assert check["last_run_at"] is None
        assert check["age_seconds"] is None
        assert check["latency_ms"] is None
        assert check["failure_code"] is None
        assert check["failure_summary"] is None
        assert check["run_key"] is None
        assert check["runbook_url"].endswith("#synthetic-production-checks")
    assert body["summary"]["missing"] == len(EXPECTED_CHECKS)
    assert body["summary"]["required_missing"] == len(REQUIRED_CHECK_KEYS)
    assert body["summary"]["passed"] == 0
    assert body["summary"]["failed"] == 0
    assert body["summary"]["healthy"] is False
    assert body["summary"]["last_run_at"] is None
    assert body["recent_history"] == []


async def test_read_api_merges_latest_status_stale_failures_history_and_redacts(
    monkeypatch, synthetic_table, client: AsyncClient, db_session: AsyncSession
):
    monkeypatch.setattr(settings, "SYNTHETIC_STALE_AFTER_SECONDS", 3600)
    now = datetime.now(timezone.utc)
    rows = [
        models.SyntheticCheckResult(
            run_key="run-fresh-pass",
            tool="production-launch-smoke",
            environment="production",
            check_key="backend.health",
            required=True,
            status="passed",
            latency_ms=125,
            observed_at=now - timedelta(seconds=10),
            failure_code=None,
            failure_summary=None,
        ),
        models.SyntheticCheckResult(
            run_key="run-fresh-failed",
            tool="production-launch-smoke",
            environment="production",
            check_key="backend.readyz",
            required=True,
            status="failed",
            latency_ms=980,
            observed_at=now - timedelta(seconds=60),
            failure_code="http_error",
            failure_summary="HTTP 503 (expected 200)",
        ),
        models.SyntheticCheckResult(
            run_key="run-stale-pass",
            tool="production-launch-smoke",
            environment="production",
            check_key="backend.jobs-health",
            required=True,
            status="passed",
            latency_ms=40,
            observed_at=now - timedelta(seconds=7200),
            failure_code=None,
            failure_summary=None,
        ),
        models.SyntheticCheckResult(
            run_key="run-optional-skipped",
            tool="production-launch-smoke",
            environment="production",
            check_key="optional.deep-ats",
            required=False,
            status="skipped",
            latency_ms=None,
            observed_at=now - timedelta(seconds=30),
            failure_code=None,
            failure_summary=None,
        ),
        # Legacy/unvalidated row inserted directly: the read API must redact
        # unsafe stored text rather than reflect it or hide the row.
        models.SyntheticCheckResult(
            run_key="run-legacy-unsafe",
            tool="production-launch-smoke",
            environment="production",
            check_key="frontend.home",
            required=True,
            status="failed",
            latency_ms=None,
            observed_at=now - timedelta(seconds=20),
            failure_code="password",
            failure_summary="see https://evil.example user@example.com password=abc",
        ),
    ]
    db_session.add_all(rows)
    for index in range(25):
        db_session.add(
            models.SyntheticCheckResult(
                run_key=f"run-history-{index}",
                tool="production-launch-smoke",
                environment="production",
                check_key="frontend.pricing",
                required=True,
                status="passed",
                latency_ms=index,
                observed_at=now - timedelta(seconds=500 + index),
                failure_code=None,
                failure_summary=None,
            )
        )
    await db_session.commit()

    admin_headers = await _headers(db_session, "admin")
    response = await client.get(
        "/admin/synthetic-checks", headers=admin_headers
    )
    assert response.status_code == 200
    raw_text = response.text
    assert "evil.example" not in raw_text
    assert "user@example.com" not in raw_text
    assert "password=abc" not in raw_text
    body = response.json()
    checks = {check["check_key"]: check for check in body["checks"]}

    health = checks["backend.health"]
    assert health["status"] == "passed"
    assert health["missing"] is False
    assert health["stale"] is False
    assert health["latency_ms"] == 125
    assert health["run_key"] == "run-fresh-pass"
    assert health["age_seconds"] is not None and health["age_seconds"] >= 0

    readyz = checks["backend.readyz"]
    assert readyz["status"] == "failed"
    assert readyz["failure_code"] == "http_error"
    assert readyz["failure_summary"] == "HTTP 503 (expected 200)"

    jobs = checks["backend.jobs-health"]
    assert jobs["status"] == "passed"
    assert jobs["stale"] is True
    assert jobs["age_seconds"] >= 3600

    optional = checks["optional.deep-ats"]
    assert optional["required"] is False
    assert optional["status"] == "skipped"
    assert optional["missing"] is False

    home = checks["frontend.home"]
    assert home["status"] == "failed"
    assert home["failure_code"] is None
    assert home["failure_summary"] == "redacted"

    assert body["summary"]["passed"] >= 2
    assert body["summary"]["failed"] >= 2
    assert body["summary"]["skipped"] >= 1
    assert body["summary"]["stale"] >= 1
    assert body["summary"]["missing"] == len(EXPECTED_CHECKS) - 6
    assert body["summary"]["healthy"] is False
    assert body["summary"]["status"] == "failed"
    assert len(body["recent_history"]) == 20
    ordered = [item["observed_at"] for item in body["recent_history"]]
    assert ordered == sorted(ordered, reverse=True)
    assert all(
        "url" not in key
        for item in body["recent_history"]
        for key in item
    )


async def test_missing_failed_stale_alert_signals_clear_on_fresh_pass_without_new_schedule(
    monkeypatch, synthetic_table, db_session: AsyncSession
):
    monkeypatch.setattr(settings, "SYNTHETIC_STALE_AFTER_SECONDS", 3600)
    monkeypatch.setattr(settings, "SYNTHETIC_CHECK_INGEST_SECRET", SECRET)
    now = datetime.now(timezone.utc)
    await db_session.execute(
        text("DELETE FROM admin_alerts WHERE dedupe_key LIKE 'synthetic.%'")
    )
    await db_session.commit()

    missing = [
        signal
        for signal in await admin_alert_service.collect_signals(db_session, now)
        if signal["dedupe_key"].startswith("synthetic.")
    ]
    assert [signal["dedupe_key"] for signal in missing] == ["synthetic.check.never_run"]
    allowed_payload_keys = {
        "check_key",
        "status",
        "age_seconds",
        "stale_after_seconds",
        "count",
        "required_missing",
    }
    for signal in missing:
        assert signal["severity"] in {"critical", "high", "medium", "low"}
        assert signal["severity"] != "warning"
        assert signal["owner"] == "Platform"
        assert set(signal["payload"]) <= allowed_payload_keys
        assert signal["payload"]["status"] == "never_run"
        assert signal["payload"]["age_seconds"] is None
        assert signal["payload"]["stale_after_seconds"] == 3600
        assert signal["payload"]["required_missing"] == len(REQUIRED_CHECK_KEYS)
        serialized = json.dumps(signal["payload"])
        assert "http://" not in serialized and "https://" not in serialized
        assert "failure_summary" not in serialized

    opened = await admin_alert_service.evaluate_alerts(db_session, now=now)
    assert opened["opened"] >= 1

    # A failed required check produces a failed signal with no summary/URL leak.
    db_session.add(
        models.SyntheticCheckResult(
            run_key="run-alert-failed",
            tool="production-launch-smoke",
            environment="production",
            check_key="backend.health",
            required=True,
            status="failed",
            latency_ms=50,
            observed_at=now,
            failure_code="http_error",
            failure_summary="HTTP 500 (expected 200)",
        )
    )
    await db_session.commit()
    failed = [
        signal
        for signal in await admin_alert_service.collect_signals(
            db_session, now + timedelta(seconds=1)
        )
        if signal["dedupe_key"] == "synthetic.check.backend.health"
    ]
    assert len(failed) == 1
    assert failed[0]["payload"]["status"] == "failed"
    assert failed[0]["payload"]["age_seconds"] == 1
    assert failed[0]["severity"] == "high"
    assert "failure_summary" not in json.dumps(failed[0])
    assert "expected 200" not in json.dumps(failed[0])

    # Fresh passes for every required check clear every synthetic alert.
    for key in REQUIRED_CHECK_KEYS:
        if key == "backend.health":
            continue
        db_session.add(
            models.SyntheticCheckResult(
                run_key="run-alert-fresh",
                tool="production-launch-smoke",
                environment="production",
                check_key=key,
                required=True,
                status="passed",
                latency_ms=10,
                observed_at=now - timedelta(seconds=5),
                failure_code=None,
                failure_summary=None,
            )
        )
    await db_session.commit()
    # A newer passing backend.health row supersedes the failed one.
    db_session.add(
        models.SyntheticCheckResult(
            run_key="run-alert-fresh-health",
            tool="production-launch-smoke",
            environment="production",
            check_key="backend.health",
            required=True,
            status="passed",
            latency_ms=12,
            observed_at=now,
            failure_code=None,
            failure_summary=None,
        )
    )
    await db_session.commit()
    cleared_now = now + timedelta(seconds=2)
    remaining = [
        signal
        for signal in await admin_alert_service.collect_signals(
            db_session, cleared_now
        )
        if signal["dedupe_key"].startswith("synthetic.")
    ]
    assert remaining == []
    resolved = await admin_alert_service.evaluate_alerts(
        db_session, now=cleared_now
    )
    assert resolved["resolved"] >= 1
    states = (
        await db_session.execute(
            text(
                "SELECT DISTINCT state FROM admin_alerts "
                "WHERE dedupe_key LIKE 'synthetic.%'"
            )
        )
    ).scalars().all()
    assert states == ["resolved"]

    # A stale required check alerts with an allowed severity and safe payload.
    monkeypatch.setattr(settings, "SYNTHETIC_STALE_AFTER_SECONDS", 1)
    stale_rows = (
        await db_session.execute(
            select(models.SyntheticCheckResult).where(
                models.SyntheticCheckResult.run_key == "run-alert-fresh"
            )
        )
    ).scalars().all()
    stale_now = max(row.observed_at for row in stale_rows) + timedelta(seconds=10)
    stale_signals = [
        signal
        for signal in await admin_alert_service.collect_signals(
            db_session, stale_now
        )
        if signal["dedupe_key"].startswith("synthetic.")
    ]
    assert stale_signals
    assert all(signal["severity"] == "medium" for signal in stale_signals)
    assert all(signal["payload"]["status"] == "stale" for signal in stale_signals)

    await db_session.execute(
        text("DELETE FROM admin_alerts WHERE dedupe_key LIKE 'synthetic.%'")
    )
    await db_session.commit()

    # Alerts ride the existing five-minute schedule; no sixth Modal schedule.
    modal_tree = ast.parse((BACKEND_DIR / "modal_app.py").read_text(encoding="utf-8"))
    scheduled = [
        node.name
        for node in ast.walk(modal_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(
            isinstance(dec, ast.Call)
            and any(keyword.arg == "schedule" for keyword in dec.keywords)
            for dec in node.decorator_list
        )
    ]
    assert len(scheduled) == 5
    assert not any("synthetic" in name.lower() for name in scheduled)


async def test_unconfigured_or_weak_secret_fails_closed_and_emits_no_alerts(
    monkeypatch, synthetic_table, db_session: AsyncSession
) -> None:
    now = datetime.now(timezone.utc)
    for weak in ("", "short-secret", "generate_with_openssl_rand_hex_32"):
        monkeypatch.setattr(settings, "SYNTHETIC_CHECK_INGEST_SECRET", weak)
        assert configured_synthetic_check_secret() is None
        raw, headers = _signed(_payload())
        assert verify_synthetic_signature(
            raw,
            timestamp=headers[SYNTHETIC_TIMESTAMP_HEADER],
            signature=headers[SYNTHETIC_SIGNATURE_HEADER],
        ) is False
        signals = [
            signal
            for signal in await admin_alert_service.collect_signals(db_session, now)
            if signal["dedupe_key"].startswith("synthetic.")
        ]
        assert signals == []

    monkeypatch.setattr(settings, "SYNTHETIC_CHECK_INGEST_SECRET", SECRET)
    assert configured_synthetic_check_secret() == SECRET


def test_future_observed_at_is_rejected() -> None:
    from app.services.synthetic_check_service import SyntheticCheckEntry

    future = datetime.now(timezone.utc) + timedelta(hours=1)
    with pytest.raises(Exception) as excinfo:
        SyntheticCheckEntry(
            check_key="backend.health",
            required=True,
            status="passed",
            observed_at=future,
        )
    assert "observed_at" in str(excinfo.value) or "future" in str(excinfo.value)


def test_smoke_script_payload_passes_server_validation() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    script = (REPO_ROOT / "scripts" / "qa" / "production-launch-smoke.mjs").as_uri()
    script_js = f"""
import {{ buildIngestPayload, sanitizeFailureSummary }} from {script!r};
const summaries = [
  'missing data: none',
  'keys file: absent',
  'csrftoken mismatch',
  'see https://example.com user@example.com secret=abc',
].map((value) => sanitizeFailureSummary(value));
const now = new Date().toISOString();
const payload = buildIngestPayload([
  {{ id: 'backend.health', required: true, outcome: 'failed', elapsedMs: 12, timestamp: now, summary: 'missing data: none' }},
  {{ id: 'backend.readyz', required: true, outcome: 'passed', elapsedMs: 5, timestamp: now, summary: 'passed' }},
  {{ id: 'optional.account', required: false, outcome: 'skipped', elapsedMs: 0, timestamp: now, summary: 'not run' }},
], 'smoke-test-run');
console.log(JSON.stringify({{ payload, summaries }}));
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script_js],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    from app.services.synthetic_check_service import SyntheticRunIngestRequest

    parsed = SyntheticRunIngestRequest.model_validate(data["payload"])
    assert len(parsed.checks) == 3
    for summary in data["summaries"]:
        assert isinstance(summary, str) and summary
        SyntheticRunIngestRequest.model_validate(
            _payload(
                checks=[
                    _check(
                        status="failed",
                        failure_code="check_failed",
                        failure_summary=summary,
                    )
                ]
            )
        )


def test_smoke_script_ingest_is_opt_in_and_payload_allowlisted() -> None:
    source = (REPO_ROOT / "scripts" / "qa" / "production-launch-smoke.mjs").read_text(
        encoding="utf-8"
    )
    assert "--ingest-url" in source
    assert "LATEXY_SMOKE_INGEST_URL" in source
    assert "LATEXY_SMOKE_INGEST_SECRET" in source
    assert "x-latexy-synthetic-timestamp" in source
    assert "x-latexy-synthetic-signature" in source
    assert "createHmac('sha256'" in source
    assert "tool: 'production-launch-smoke'" in source
    assert "environment: 'production'" in source
    assert "sanitizeFailureSummary" in source
    assert "synthetic check ingestion failed" in source
    # Default remains read-only: ingestion only runs when configured.
    assert "if (config.ingestUrl) {" in source
    assert "await ingestSyntheticRun(config, recorder.checks)" in source
    payload_start = source.index("function buildIngestPayload")
    payload_end = source.index("function signIngestPayload")
    payload_source = source[payload_start:payload_end]
    assert "check_key" in payload_source
    assert "failure_summary" in payload_source
    assert "url:" not in payload_source
    assert "config" not in payload_source
    assert "headers" not in payload_source
    assert "cookies" not in payload_source
