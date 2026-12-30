"""Release markers: migration guard, admin API, audit, signed deploy hook."""

from __future__ import annotations

import importlib.util
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.services.deployment_event_service import (
    DEPLOY_EVENT_SIGNATURE_HEADER,
    DEPLOY_EVENT_TIMESTAMP_HEADER,
    append_deployment_event,
    sign_deploy_event_payload,
    verify_deploy_event_signature,
)

SHA_ONE = "1" * 40
SHA_TWO = "2" * 40
SHA_THREE = "3" * 40
SECRET = "test-deploy-event-ingest-secret"
REASON = "Backfill production release marker from deployment log"


def _load_migration():
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0116_release_events.py"
    spec = importlib.util.spec_from_file_location("release_events_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_release_events_migration_contract_and_append_only_trigger() -> None:
    migration = _load_migration()
    assert migration.revision == "0116_release_events"
    assert migration.down_revision == "0115_pdf_accessibility_status"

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
    assert table_name == "deployment_events"
    columns = {item.name: item for item in items if hasattr(item, "name") and hasattr(item, "type")}
    assert set(columns) == {
        "id",
        "commit_sha",
        "environment",
        "deployed_at",
        "release_label",
        "source",
        "idempotency_key",
        "recorded_at",
    }
    assert columns["commit_sha"].type.length == 40
    assert columns["environment"].type.length == 32
    assert columns["release_label"].nullable is True
    assert columns["release_label"].type.length == 120
    assert columns["source"].type.length == 32
    assert columns["idempotency_key"].type.length == 160
    assert columns["deployed_at"].type.timezone is True
    assert columns["recorded_at"].type.timezone is True
    constraint_names = {
        item.name for item in items if getattr(item, "name", None) is not None and not hasattr(item, "type")
    }
    assert {
        "ck_deployment_events_commit_sha",
        "ck_deployment_events_environment",
        "ck_deployment_events_release_label",
        "ck_deployment_events_source",
        "ck_deployment_events_idempotency_key",
        "uq_deployment_events_idempotency_key",
    } <= constraint_names
    index_names = {call[1] for call in calls if call[0] == "create_index"}
    assert index_names == {
        "idx_deployment_events_environment_deployed_at",
        "idx_deployment_events_commit_sha",
    }
    executed = "\n".join(call[1] for call in calls if call[0] == "execute")
    assert "BEFORE UPDATE OR DELETE ON deployment_events" in executed
    assert "deployment_events is append-only" in executed

    calls.clear()
    migration.downgrade()
    assert ("drop_table", "deployment_events") in calls
    assert any(
        call[0] == "execute" and "DROP TRIGGER IF EXISTS deployment_events_append_only" in call[1]
        for call in calls
    )


@pytest.fixture
async def events_table(db_session: AsyncSession):
    table = await db_session.scalar(text("SELECT to_regclass('public.deployment_events')"))
    if table is None:
        pytest.skip("0116_release_events migration is not applied in this test database")
    await db_session.execute(text("TRUNCATE TABLE deployment_events"))
    await db_session.commit()
    yield
    await db_session.execute(text("TRUNCATE TABLE deployment_events"))
    await db_session.commit()


async def _create_user(db: AsyncSession, *, role: str) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, :name, :role, true, 'free', 'active', false)"
        ),
        {
            "id": user_id,
            "email": f"release_{user_id.replace('-', '')}@example.com",
            "name": "Release Marker User",
            "role": role,
        },
    )
    await db.commit()
    return user_id


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"release_sess_{uuid.uuid4().hex}"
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


def _admin_payload(**overrides):
    body = {
        "commit_sha": SHA_ONE,
        "environment": "production",
        "deployed_at": "2026-12-20T10:15:00Z",
        "release_label": "v1.2.3",
        "idempotency_key": f"admin-test-{uuid.uuid4().hex}",
        "reason": REASON,
    }
    body.update(overrides)
    return body


def _signed_hook(
    *,
    commit_sha: str = SHA_ONE,
    idempotency_key: str | None = None,
    deployed_at: str = "2026-12-20T10:15:00Z",
    environment: str = "production",
    release_label: str | None = "production-1111111",
    extra: dict | None = None,
    timestamp: int | None = None,
    secret: str = SECRET,
) -> tuple[bytes, dict[str, str]]:
    payload = {
        "commit_sha": commit_sha,
        "environment": environment,
        "deployed_at": deployed_at,
        "release_label": release_label,
        "idempotency_key": idempotency_key or f"github:deploy-modal:{uuid.uuid4().hex}:1",
    }
    if extra:
        payload.update(extra)
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    signed_at = int(time.time()) if timestamp is None else timestamp
    signature = sign_deploy_event_payload(secret, signed_at, body)
    headers = {
        "content-type": "application/json",
        DEPLOY_EVENT_TIMESTAMP_HEADER: str(signed_at),
        DEPLOY_EVENT_SIGNATURE_HEADER: signature,
    }
    return body, headers


async def test_admin_release_routes_require_admin(
    client: AsyncClient, db_session: AsyncSession, events_table
):
    unauthenticated = await client.get("/admin/releases")
    assert unauthenticated.status_code == 401
    unauthenticated_post = await client.post("/admin/releases", json=_admin_payload())
    assert unauthenticated_post.status_code == 401

    support_headers = await _headers(db_session, "support")
    forbidden = await client.get("/admin/releases", headers=support_headers)
    assert forbidden.status_code == 403
    forbidden_post = await client.post(
        "/admin/releases", json=_admin_payload(), headers=support_headers
    )
    assert forbidden_post.status_code == 403

    admin_headers = await _headers(db_session, "admin")
    allowed = await client.get("/admin/releases", headers=admin_headers)
    assert allowed.status_code == 200
    created = await client.post(
        "/admin/releases", json=_admin_payload(), headers=admin_headers
    )
    assert created.status_code == 201, created.text


async def test_admin_release_create_is_audited_and_idempotent(
    client: AsyncClient, db_session: AsyncSession, events_table
):
    headers = await _headers(db_session)
    idempotency_key = f"manual-{uuid.uuid4().hex}"
    payload = _admin_payload(idempotency_key=idempotency_key)

    created = await client.post("/admin/releases", json=payload, headers=headers)
    assert created.status_code == 201, created.text
    event = created.json()
    assert event["commit_sha"] == SHA_ONE
    assert event["environment"] == "production"
    assert event["deployed_at"] == "2026-12-20T10:15:00Z"
    assert event["release_label"] == "v1.2.3"
    assert event["source"] == "admin_manual"
    assert event["idempotency_key"] == idempotency_key
    assert event["recorded_at"].endswith("Z")

    audit_rows = (
        await db_session.execute(
            text(
                "SELECT action, target_type, target_id, reason, after "
                "FROM admin_audit_log WHERE target_type = 'deployment_event' AND target_id = :tid"
            ),
            {"tid": event["id"]},
        )
    ).mappings().all()
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "deployment_event.create"
    assert audit_rows[0]["target_id"] == event["id"]
    assert audit_rows[0]["reason"] == REASON
    assert audit_rows[0]["after"]["commit_sha"] == SHA_ONE
    assert audit_rows[0]["after"]["idempotency_key"] == idempotency_key

    duplicate = await client.post("/admin/releases", json=payload, headers=headers)
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json()["id"] == event["id"]
    count = await db_session.scalar(text("SELECT count(*) FROM deployment_events"))
    assert count == 1
    audit_count = await db_session.scalar(
        text(
            "SELECT count(*) FROM admin_audit_log "
            "WHERE target_type = 'deployment_event' AND target_id = :tid"
        ),
        {"tid": event["id"]},
    )
    assert audit_count == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"commit_sha": "A" * 40},
        {"commit_sha": "1" * 39},
        {"commit_sha": "g" * 40},
        {"environment": "staging"},
        {"environment": "development"},
        {"deployed_at": "2026-12-20T10:15:00"},
        {"release_label": "x" * 121},
        {"release_label": "   "},
        {"idempotency_key": ""},
        {"idempotency_key": "k" * 161},
        {"reason": "x"},
        {"unexpected": "field"},
    ],
)
async def test_admin_release_rejects_invalid_payload(
    client: AsyncClient, db_session: AsyncSession, events_table, overrides: dict
):
    headers = await _headers(db_session)
    response = await client.post(
        "/admin/releases", json=_admin_payload(**overrides), headers=headers
    )
    assert response.status_code == 422, response.text
    count = await db_session.scalar(text("SELECT count(*) FROM deployment_events"))
    assert count == 0


async def test_admin_release_requires_reason(
    client: AsyncClient, db_session: AsyncSession, events_table
):
    headers = await _headers(db_session)
    payload = _admin_payload()
    payload.pop("reason")
    response = await client.post("/admin/releases", json=payload, headers=headers)
    assert response.status_code == 422


async def test_release_window_filtering_sorting_and_explicit_empty_state(
    client: AsyncClient, db_session: AsyncSession, events_table
):
    headers = await _headers(db_session)
    empty = await client.get("/admin/releases", params={"days": 30}, headers=headers)
    assert empty.status_code == 200
    empty_body = empty.json()
    assert empty_body["empty"] is True
    assert empty_body["count"] == 0
    assert empty_body["events"] == []
    assert empty_body["empty_state"]["code"] == "no_deployment_events"
    assert "No production deployment events" in empty_body["empty_state"]["message"]
    assert empty_body["window"]["timezone"] == "UTC"
    assert empty_body["window"]["start"].endswith("Z")
    assert empty_body["window"]["end"].endswith("Z")
    assert empty_body["read_only"] is True

    now = datetime.now(timezone.utc)
    for sha, key, delta_days in (
        (SHA_ONE, "window-old", 60),
        (SHA_TWO, "window-mid", 20),
        (SHA_THREE, "window-new", 2),
    ):
        row, created = await append_deployment_event(
            db_session,
            commit_sha=sha,
            environment="production",
            deployed_at=now - timedelta(days=delta_days),
            release_label=None,
            source="admin_manual",
            idempotency_key=key,
        )
        assert created and row.commit_sha == sha
    await db_session.commit()

    for days, expected in ((7, [SHA_THREE]), (30, [SHA_TWO, SHA_THREE]), (90, [SHA_ONE, SHA_TWO, SHA_THREE])):
        response = await client.get("/admin/releases", params={"days": days}, headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["empty"] is False
        assert body["empty_state"] is None
        assert body["days"] == days
        assert [event["commit_sha"] for event in body["events"]] == expected
        assert all(event["deployed_at"].endswith("Z") for event in body["events"])

    for invalid_days in (0, 366, -1):
        response = await client.get(
            "/admin/releases", params={"days": invalid_days}, headers=headers
        )
        assert response.status_code == 422


async def test_signed_deploy_hook_valid_duplicate_and_validation(
    client: AsyncClient, db_session: AsyncSession, events_table, monkeypatch
):
    monkeypatch.setattr(settings, "DEPLOY_EVENT_INGEST_SECRET", SECRET)
    idempotency_key = f"github:deploy-modal:{uuid.uuid4().hex}:1"
    body, headers = _signed_hook(idempotency_key=idempotency_key)

    response = await client.post("/internal/deploy-events", content=body, headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "recorded"
    assert data["created"] is True
    assert data["event"]["commit_sha"] == SHA_ONE
    assert data["event"]["source"] == "deploy_hook"
    assert data["event"]["idempotency_key"] == idempotency_key
    assert SECRET not in response.text
    assert "http" not in json.dumps(data).lower()

    duplicate = await client.post("/internal/deploy-events", content=body, headers=headers)
    assert duplicate.status_code == 200, duplicate.text
    duplicate_body = duplicate.json()
    assert duplicate_body["status"] == "unchanged"
    assert duplicate_body["created"] is False
    assert duplicate_body["event"]["id"] == data["event"]["id"]
    count = await db_session.scalar(text("SELECT count(*) FROM deployment_events"))
    assert count == 1

    extra_body, extra_headers = _signed_hook(extra={"url": "https://secret.example"})
    rejected = await client.post(
        "/internal/deploy-events", content=extra_body, headers=extra_headers
    )
    assert rejected.status_code == 422
    assert "secret.example" not in rejected.text
    build = await client.post(
        "/internal/deploy-events",
        content=body,
        headers=headers | {"x-unknown": "value"},
    )
    assert build.status_code == 200


async def test_signed_deploy_hook_rejects_invalid_signatures_and_replays(
    client: AsyncClient, db_session: AsyncSession, events_table, monkeypatch
):
    monkeypatch.setattr(settings, "DEPLOY_EVENT_INGEST_SECRET", SECRET)
    body, headers = _signed_hook()

    tampered = await client.post(
        "/internal/deploy-events",
        content=body.replace(SHA_ONE.encode(), SHA_TWO.encode()),
        headers=headers,
    )
    assert tampered.status_code == 401

    wrong_secret_body, wrong_secret_headers = _signed_hook(secret="different-secret")
    wrong_secret = await client.post(
        "/internal/deploy-events", content=wrong_secret_body, headers=wrong_secret_headers
    )
    assert wrong_secret.status_code == 401

    missing = await client.post(
        "/internal/deploy-events",
        content=body,
        headers={"content-type": "application/json"},
    )
    assert missing.status_code == 401

    replayed_body, replayed_headers = _signed_hook(timestamp=int(time.time()) - 1000)
    replayed = await client.post(
        "/internal/deploy-events", content=replayed_body, headers=replayed_headers
    )
    assert replayed.status_code == 401

    future_body, future_headers = _signed_hook(timestamp=int(time.time()) + 1000)
    future = await client.post(
        "/internal/deploy-events", content=future_body, headers=future_headers
    )
    assert future.status_code == 401

    malformed = dict(headers)
    malformed[DEPLOY_EVENT_TIMESTAMP_HEADER] = "not-a-timestamp"
    bad_timestamp = await client.post("/internal/deploy-events", content=body, headers=malformed)
    assert bad_timestamp.status_code == 401

    non_ascii = await client.post(
        "/internal/deploy-events",
        content=body,
        headers={
            DEPLOY_EVENT_TIMESTAMP_HEADER: headers[DEPLOY_EVENT_TIMESTAMP_HEADER],
            DEPLOY_EVENT_SIGNATURE_HEADER.encode("ascii"): ("\u00e9" * 64).encode("latin-1"),
        },
    )
    assert non_ascii.status_code == 401

    count = await db_session.scalar(text("SELECT count(*) FROM deployment_events"))
    assert count == 0


async def test_signed_deploy_hook_fails_closed_when_secret_unset(
    client: AsyncClient, events_table, monkeypatch
):
    monkeypatch.setattr(settings, "DEPLOY_EVENT_INGEST_SECRET", "")
    body, headers = _signed_hook(secret="anything")
    response = await client.post("/internal/deploy-events", content=body, headers=headers)
    assert response.status_code == 503
    assert "not configured" in response.text.lower()


def test_deploy_hook_signature_rejects_non_ascii_and_malformed_headers() -> None:
    body = b'{"commit_sha":"' + SHA_ONE.encode() + b'"}'
    now = int(time.time())
    assert verify_deploy_event_signature(
        body,
        timestamp=str(now),
        signature="\u00e9" * 64,
        secret=SECRET,
        now=now,
    ) is False
    assert verify_deploy_event_signature(
        body,
        timestamp=str(now),
        signature="not-hex",
        secret=SECRET,
        now=now,
    ) is False
    assert verify_deploy_event_signature(
        body,
        timestamp="\u0661\u0662\u0663",
        signature="0" * 64,
        secret=SECRET,
        now=now,
    ) is False


def test_release_marker_workflow_step_is_held_release_only_and_after_verification() -> None:
    repo = Path(__file__).resolve().parents[2]
    workflow_path = repo / ".github" / "workflows" / "deploy-modal.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["deploy"]["steps"]
    names = [step.get("name") for step in steps]
    marker_name = "Record production release marker"
    assert marker_name in names
    marker = steps[names.index(marker_name)]
    condition = marker["if"]
    assert "steps.deployment_phase.outputs.phase == 'held-release'" in condition
    assert "held-cutover" not in condition
    assert marker["env"]["DEPLOY_EVENT_INGEST_SECRET"] == "${{ secrets.DEPLOY_EVENT_INGEST_SECRET }}"
    assert marker["env"]["BACKEND_URL"].startswith("https://")
    script = marker["run"]
    assert "DEPLOY_EVENT_INGEST_SECRET" in script
    assert "Release marker skipped" in script
    assert "github:deploy-modal:{os.environ['GITHUB_RUN_ID']}:{os.environ['GITHUB_RUN_ATTEMPT']}" in script
    assert "X-Latexy-Deploy-Timestamp" in script
    assert "X-Latexy-Deploy-Signature" in script
    assert "hashlib.sha256" in script
    assert "--retry 3" in script
    assert "Release marker not recorded" in script
    assert "POST /admin/releases" in script
    assert "$DEPLOY_SHA" in script
    assert "catalog" in marker_name.lower() or names.index(marker_name) > names.index(
        "Verify source template catalog and assets"
    )
    for earlier in (
        "Verify serving backend revision",
        "Verify production backend health",
        "Verify source template catalog and assets",
    ):
        assert names.index(marker_name) > names.index(earlier)


async def test_deployment_events_database_trigger_and_checks(
    db_session: AsyncSession, events_table
):
    row, created = await append_deployment_event(
        db_session,
        commit_sha=SHA_ONE,
        environment="production",
        deployed_at=datetime.now(timezone.utc),
        release_label="v1",
        source="deploy_hook",
        idempotency_key="trigger-test",
    )
    assert created
    row_id = row.id
    await db_session.commit()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            text("UPDATE deployment_events SET release_label = 'rewritten' WHERE id = :id"),
            {"id": row_id},
        )
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            text("DELETE FROM deployment_events WHERE id = :id"), {"id": row_id}
        )
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(DBAPIError):
        await db_session.execute(
            text(
                "INSERT INTO deployment_events "
                "(id, commit_sha, environment, deployed_at, source, idempotency_key) "
                "VALUES (:id, :sha, 'production', now(), 'deploy_hook', 'bad-check')"
            ),
            {"id": str(uuid.uuid4()), "sha": "NOT-A-SHA"},
        )
        await db_session.commit()
    await db_session.rollback()
