"""PDF artifact lifecycle visibility and guarded orphan cleanup (#2118)."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from datetime import datetime, timedelta, timezone

from httpx import AsyncClient
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import (
    AdminAuditLog,
    Compilation,
    GdprLegalHold,
    JobFinalization,
    LegalCase,
    RenderArtifactManifest,
    UsageAnalytics,
)
from app.services import artifact_lifecycle_service, storage_service
from app.services.render_engine import retention
from test.test_admin_operations_api import _create_user, _headers

ANCIENT = timedelta(days=60)


def _hex64() -> str:
    return (uuid.uuid4().hex + uuid.uuid4().hex)[:64]


def _object(key: str, size: int, *, age: timedelta) -> dict:
    return {
        "key": key,
        "size": size,
        "last_modified": datetime.now(timezone.utc) - age,
    }


async def _seed_manifest(
    db: AsyncSession,
    *,
    key: str,
    size: int,
    created_at: datetime,
    expires_at: datetime,
    user_id: str | None = None,
    owner_kind: str = "device",
) -> str:
    job_id = f"test_artifact_{uuid.uuid4().hex}"
    db.add(
        JobFinalization(
            id=str(uuid.uuid4()),
            job_id=job_id,
            user_id=user_id,
            owner_token="owner",
            owner_epoch=1,
            state="completed",
            expires_at=expires_at,
        )
    )
    await db.flush()
    artifact_id = _hex64()
    db.add(
        RenderArtifactManifest(
            artifact_id=artifact_id,
            job_id=job_id,
            owner_epoch=1,
            owner_token_sha256="b" * 64,
            owner_scope_kind=owner_kind,
            manifest_key=f"{retention.PREFIX}{_hex64()}/manifests/{artifact_id}.json",
            pdf_key=key,
            payload={"pdf": {"key": key, "size": size}, "synctex": None, "geometry": None},
            created_at=created_at,
            expires_at=expires_at,
        )
    )
    await db.commit()
    return job_id


async def _seed_compilation(
    db: AsyncSession,
    *,
    key: str,
    accepted: bool,
    user_id: str | None = None,
) -> None:
    db.add(
        Compilation(
            id=str(uuid.uuid4()),
            user_id=user_id,
            job_id=f"test_artifact_comp_{uuid.uuid4().hex}",
            status="completed",
            pdf_path=key,
            artifact_accepted=accepted,
        )
    )
    await db.commit()


async def _seed_hold(db: AsyncSession, user_id: str) -> None:
    case = LegalCase(
        id=str(uuid.uuid4()),
        case_number=f"TEST-LIFECYCLE-{uuid.uuid4().hex[:12]}",
        title="Lifecycle test",
        created_by="test-admin",
    )
    db.add(case)
    await db.flush()
    db.add(
        GdprLegalHold(
            id=str(uuid.uuid4()),
            case_id=case.id,
            user_id=user_id,
            scope_type="user",
            scope_id=user_id,
            reason="Litigation hold for lifecycle test",
            placed_by="test-admin",
            placed_email="admin@example.com",
            active=True,
        )
    )
    await db.commit()


def _patch_storage(monkeypatch, objects: list[dict], deleted: list[str]):
    monkeypatch.setattr(retention, "storage_database_bound", lambda: True)
    monkeypatch.setattr(
        storage_service,
        "list_object_page",
        lambda *args, **kwargs: (objects, None),
    )
    monkeypatch.setattr(
        storage_service,
        "delete_object",
        lambda key: deleted.append(key) or True,
    )


async def _report(client: AsyncClient, headers: dict[str, str]) -> dict:
    response = await client.get("/admin/operations/artifacts/lifecycle", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def test_artifact_lifecycle_is_admin_only(client: AsyncClient, db_session: AsyncSession) -> None:
    admin = await _headers(db_session, "admin")
    user = await _headers(db_session, "user")
    support = await _headers(db_session, "support")

    assert (await client.get("/admin/operations/artifacts/lifecycle")).status_code == 401
    assert (
        await client.get("/admin/operations/artifacts/lifecycle", headers=user)
    ).status_code == 403
    assert (
        await client.get("/admin/operations/artifacts/lifecycle", headers=support)
    ).status_code == 403
    assert (
        await client.get("/admin/operations/artifacts/lifecycle", headers=admin)
    ).status_code == 200

    assert (await client.post("/admin/operations/artifacts/cleanup", json={})).status_code == 401
    denied = await client.post(
        "/admin/operations/artifacts/cleanup",
        headers=user,
        json={"reason": "test cleanup", "dry_run": True},
    )
    assert denied.status_code == 403


async def test_report_reconciles_manifests_and_storage_without_writes(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
) -> None:
    admin = await _headers(db_session, "admin")
    now = datetime.now(timezone.utc)
    user_id, email = await _create_user(db_session)
    held_user_id, held_email = await _create_user(db_session)
    await _seed_hold(db_session, held_user_id)

    active_key = f"{retention.PREFIX}tenant/pdf/active.pdf"
    accepted_key = f"{retention.PREFIX}tenant/pdf/accepted.pdf"
    unaccepted_key = f"{retention.PREFIX}tenant/pdf/unaccepted.pdf"
    held_key = f"{retention.PREFIX}tenant/pdf/held.pdf"
    expired_key = f"{retention.PREFIX}tenant/pdf/expired.pdf"
    orphan_key = f"{retention.PREFIX}tenant/pdf/orphan.pdf"
    recent_key = f"{retention.PREFIX}tenant/pdf/recent.pdf"

    await _seed_manifest(
        db_session, key=active_key, size=1000, created_at=now - timedelta(hours=2),
        expires_at=now + timedelta(days=1), user_id=user_id, owner_kind="user",
    )
    await _seed_manifest(
        db_session, key=expired_key, size=2000, created_at=now - ANCIENT,
        expires_at=now - timedelta(hours=1),
    )
    await _seed_manifest(
        db_session, key=held_key, size=5000, created_at=now - timedelta(days=2),
        expires_at=now + timedelta(days=2), user_id=held_user_id, owner_kind="user",
    )
    await _seed_compilation(db_session, key=accepted_key, accepted=True)
    await _seed_compilation(db_session, key=unaccepted_key, accepted=False)

    telemetry_bytes = 999
    db_session.add(
        UsageAnalytics(
            id=str(uuid.uuid4()),
            action=retention.SWEEP_TELEMETRY_ACTION,
            resource_type="render_artifact_gc",
            event_metadata={
                "scanned": 77,
                "deleted": 4,
                "protected": 70,
                "failed": 2,
                "failed_keys": [orphan_key],
                "manifest_count": 3,
                "manifest_bytes": telemetry_bytes,
            },
            created_at=now,
        )
    )
    await db_session.commit()

    objects = [
        _object(active_key, 1000, age=timedelta(hours=2)),
        _object(accepted_key, 3000, age=timedelta(days=2)),
        _object(unaccepted_key, 4000, age=timedelta(days=2)),
        _object(held_key, 5000, age=timedelta(days=2)),
        _object(expired_key, 2000, age=ANCIENT),
        _object(orphan_key, 6000, age=timedelta(days=2)),
        _object(recent_key, 700, age=timedelta(minutes=5)),
        _object(retention.DATABASE_MARKER, 10, age=ANCIENT),
    ]
    deleted: list[str] = []
    _patch_storage(monkeypatch, objects, deleted)

    before_analytics = int(
        (await db_session.execute(select(func.count()).select_from(UsageAnalytics))).scalar_one()
    )
    body = await _report(client, admin)
    after_analytics = int(
        (await db_session.execute(select(func.count()).select_from(UsageAnalytics))).scalar_one()
    )
    assert before_analytics == after_analytics, "a read must not write analytics"
    assert deleted == []

    manifests = body["manifests"]
    assert manifests["total"]["count"] == sum(
        bucket["count"] for bucket in manifests["states"].values()
    )
    assert manifests["total"]["bytes"] == sum(
        bucket["bytes"] for bucket in manifests["states"].values()
    )
    assert manifests["states"]["expired"]["count"] >= 1
    assert manifests["references"]["accepted_canonical_paths"] >= 1
    assert manifests["references"]["unaccepted_canonical_paths"] >= 1
    assert manifests["references"]["legal_hold_manifests"] >= 1
    assert manifests["references"]["legal_hold_compilations"] == 0

    storage = body["storage"]
    assert storage["status"] == "ok"
    assert storage["complete"] is True
    assert storage["scanned"] == {"count": 8, "bytes": 21710}
    assert storage["states"]["referenced"] == {"count": 3, "bytes": 6000}
    assert storage["states"]["unaccepted_reference"] == {"count": 1, "bytes": 4000}
    assert storage["states"]["legal_hold"] == {"count": 1, "bytes": 5000}
    assert storage["states"]["recent"] == {"count": 1, "bytes": 700}
    assert storage["states"]["orphan_candidate"] == {"count": 1, "bytes": 6000}
    assert storage["states"]["database_marker"] == {"count": 1, "bytes": 10}
    assert sum(bucket["count"] for bucket in storage["states"].values()) == 8
    assert storage["orphan_candidates"]["count"] == 1
    assert storage["orphan_candidates"]["bytes"] == 6000
    assert storage["orphan_candidates"]["keys"][0]["key"] == orphan_key

    assert body["last_sweep"]["failed"] == 2
    assert body["last_sweep"]["manifest_bytes"] == telemetry_bytes
    assert body["failed_deletions"]["failed_last_7d"] >= 2
    assert orphan_key in body["failed_deletions"]["failed_keys"]
    assert body["growth"]["change_since_last_sweep_bytes"] == (
        manifests["total"]["bytes"] - telemetry_bytes
    )
    assert body["aggregate_only"] is True
    assert body["minimum_cohort_size"] == 5
    assert body["suppression"]["aggregate_only"] is True
    assert body["safety"]["protects_referenced"] is True
    assert body["safety"]["protects_unaccepted"] is True
    assert body["safety"]["protects_legal_hold"] is True
    assert body["safety"]["reads_object_contents"] is False

    serialized = json.dumps(body)
    for forbidden in (email, held_email, "user_id", '"email"', "%PDF", "latex_content"):
        assert forbidden not in serialized


async def test_scheduled_sweep_records_failed_deletions_without_user_attribution(
    db_session_factory, monkeypatch
) -> None:
    orphan = f"{retention.PREFIX}tenant/pdf/sweep-fails.pdf"
    monkeypatch.setattr(retention, "storage_database_bound", lambda: True)
    monkeypatch.setattr(
        retention.storage_service,
        "list_object_page",
        lambda *args, **kwargs: ([_object(orphan, 123, age=timedelta(days=2))], None),
    )

    def _fail(_key: str) -> bool:
        raise RuntimeError("storage provider rejected delete")

    monkeypatch.setattr(retention.storage_service, "delete_object", _fail)

    result = await retention.sweep_artifacts(factory=db_session_factory)
    assert result["failed"] == 1
    assert result["failed_keys"] == [orphan]
    assert result["deleted"] == 0

    async with db_session_factory() as session:
        telemetry = (
            await session.execute(
                select(UsageAnalytics)
                .where(
                    UsageAnalytics.action == retention.SWEEP_TELEMETRY_ACTION,
                    UsageAnalytics.resource_type == "render_artifact_gc",
                )
                .order_by(UsageAnalytics.created_at.desc())
            )
        ).scalars().first()
        assert telemetry is not None
        assert telemetry.user_id is None
        assert telemetry.device_fingerprint is None
        assert telemetry.event_metadata["failed"] == 1
        assert telemetry.event_metadata["failed_keys"] == [orphan]
        assert telemetry.event_metadata["scanned"] == 1


async def test_dry_run_reports_counts_and_bytes_without_deleting(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
) -> None:
    admin = await _headers(db_session, "admin")
    orphan_a = f"{retention.PREFIX}tenant/pdf/dry-a.pdf"
    orphan_b = f"{retention.PREFIX}tenant/pdf/dry-b.pdf"
    referenced = f"{retention.PREFIX}tenant/pdf/dry-referenced.pdf"
    recent = f"{retention.PREFIX}tenant/pdf/dry-recent.pdf"
    await _seed_compilation(db_session, key=referenced, accepted=True)
    deleted: list[str] = []
    _patch_storage(
        monkeypatch,
        [
            _object(orphan_a, 111, age=timedelta(days=2)),
            _object(orphan_b, 222, age=timedelta(days=2)),
            _object(referenced, 333, age=timedelta(days=2)),
            _object(recent, 444, age=timedelta(minutes=5)),
        ],
        deleted,
    )

    response = await client.post(
        "/admin/operations/artifacts/cleanup",
        headers=admin,
        json={"reason": "Dry-run lifecycle check", "dry_run": True},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["dry_run"] is True
    assert {item["key"] for item in body["candidates"]["keys"]} == {orphan_a, orphan_b}
    assert body["candidates"]["count"] == 2
    assert body["candidates"]["bytes"] == 333
    assert body["would_delete"] == {"count": 2, "bytes": 333}
    assert body["deleted"] == {"count": 0, "bytes": 0}
    assert deleted == []

    audit = (
        await db_session.execute(
            select(AdminAuditLog).where(AdminAuditLog.action == "artifact.cleanup.dry_run")
        )
    ).scalars().all()
    assert any(row.reason == "Dry-run lifecycle check" for row in audit)


async def test_cleanup_deletes_only_strictly_unreferenced_objects(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
) -> None:
    admin_token = await _headers(db_session, "admin")
    now = datetime.now(timezone.utc)
    user_id, _email = await _create_user(db_session)
    held_user_id, _held_email = await _create_user(db_session)
    await _seed_hold(db_session, held_user_id)

    orphan_a = f"{retention.PREFIX}tenant/pdf/delete-a.pdf"
    orphan_b = f"{retention.PREFIX}tenant/pdf/delete-b.pdf"
    active_key = f"{retention.PREFIX}tenant/pdf/protected-active.pdf"
    expired_key = f"{retention.PREFIX}tenant/pdf/protected-expired.pdf"
    unaccepted_key = f"{retention.PREFIX}tenant/pdf/protected-unaccepted.pdf"
    held_key = f"{retention.PREFIX}tenant/pdf/protected-held.pdf"
    recent_key = f"{retention.PREFIX}tenant/pdf/protected-recent.pdf"

    await _seed_manifest(
        db_session, key=active_key, size=10, created_at=now - timedelta(days=2),
        expires_at=now + timedelta(days=2), user_id=user_id, owner_kind="user",
    )
    await _seed_manifest(
        db_session, key=expired_key, size=20, created_at=now - ANCIENT,
        expires_at=now - timedelta(days=30),
    )
    await _seed_manifest(
        db_session, key=held_key, size=30, created_at=now - timedelta(days=2),
        expires_at=now + timedelta(days=2), user_id=held_user_id, owner_kind="user",
    )
    await _seed_compilation(db_session, key=unaccepted_key, accepted=False)

    deleted: list[str] = []
    _patch_storage(
        monkeypatch,
        [
            _object(orphan_a, 100, age=timedelta(days=2)),
            _object(orphan_b, 200, age=timedelta(days=2)),
            _object(active_key, 10, age=timedelta(days=2)),
            _object(expired_key, 20, age=ANCIENT),
            _object(unaccepted_key, 40, age=timedelta(days=2)),
            _object(held_key, 30, age=timedelta(days=2)),
            _object(recent_key, 50, age=timedelta(minutes=5)),
        ],
        deleted,
    )

    response = await client.post(
        "/admin/operations/artifacts/cleanup",
        headers=admin_token,
        json={
            "reason": "Remove verified orphan PDFs",
            "dry_run": False,
            "confirm": True,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(deleted) == {orphan_a, orphan_b}
    assert body["deleted"] == {"count": 2, "bytes": 300}
    assert body["failed"]["count"] == 0
    assert body["protected"]["referenced"]["count"] == 2
    assert body["protected"]["unaccepted_reference"]["count"] == 1
    assert body["protected"]["legal_hold"]["count"] == 1
    assert body["protected"]["recent"]["count"] == 1

    audit = (
        await db_session.execute(
            select(AdminAuditLog).where(AdminAuditLog.action == "artifact.cleanup.run")
        )
    ).scalars().all()
    assert any(
        row.reason == "Remove verified orphan PDFs" and row.target_type == "render_artifact"
        for row in audit
    )
    telemetry = (
        await db_session.execute(
            select(UsageAnalytics).where(
                UsageAnalytics.action == retention.MANUAL_CLEANUP_TELEMETRY_ACTION,
                UsageAnalytics.resource_type == "render_artifact_gc",
            ).order_by(UsageAnalytics.created_at.desc())
        )
    ).scalars().first()
    assert telemetry is not None
    assert telemetry.user_id is None
    assert telemetry.device_fingerprint is None
    assert telemetry.event_metadata["deleted"] == 2
    assert telemetry.event_metadata["deleted_bytes"] == 300


async def test_failed_deletion_is_visible_and_audited(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
) -> None:
    admin = await _headers(db_session, "admin")
    orphan = f"{retention.PREFIX}tenant/pdf/delete-fails.pdf"
    deleted: list[str] = []
    monkeypatch.setattr(retention, "storage_database_bound", lambda: True)
    monkeypatch.setattr(
        storage_service, "list_object_page", lambda *args, **kwargs: ([_object(orphan, 900, age=timedelta(days=3))], None)
    )

    def _fail(_key: str) -> bool:
        raise RuntimeError("storage provider rejected delete")

    monkeypatch.setattr(storage_service, "delete_object", _fail)

    response = await client.post(
        "/admin/operations/artifacts/cleanup",
        headers=admin,
        json={"reason": "Exercise failed delete path", "dry_run": False, "confirm": True},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert deleted == []
    assert body["deleted"] == {"count": 0, "bytes": 0}
    assert body["failed"]["count"] == 1
    assert body["failed"]["bytes"] == 900
    assert body["failed"]["keys"] == [orphan]

    audit = (
        await db_session.execute(
            select(AdminAuditLog).where(AdminAuditLog.action == "artifact.cleanup.run")
        )
    ).scalars().all()
    assert any(row.reason == "Exercise failed delete path" for row in audit)


async def test_wrong_storage_binding_refuses_cleanup_and_withholds_orphans(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
) -> None:
    admin = await _headers(db_session, "admin")
    monkeypatch.setattr(retention, "storage_database_bound", lambda: False)

    def _forbidden(*args, **kwargs):
        raise AssertionError("unbound storage must not be listed for cleanup")

    monkeypatch.setattr(storage_service, "list_object_page", _forbidden)

    response = await client.post(
        "/admin/operations/artifacts/cleanup",
        headers=admin,
        json={"reason": "Unbound cleanup check", "dry_run": True},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "storage_database_binding_unavailable"

    report = await _report(client, admin)
    assert report["storage"]["status"] == "refused"
    assert report["storage"]["orphan_candidates"] == {"count": 0, "bytes": 0, "keys": []}


async def test_cleanup_requires_reason_and_confirmation(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
) -> None:
    admin = await _headers(db_session, "admin")
    _patch_storage(monkeypatch, [], [])

    missing_confirm = await client.post(
        "/admin/operations/artifacts/cleanup",
        headers=admin,
        json={"reason": "Real cleanup", "dry_run": False},
    )
    assert missing_confirm.status_code == 422
    missing_reason = await client.post(
        "/admin/operations/artifacts/cleanup",
        headers=admin,
        json={"dry_run": False, "confirm": True},
    )
    assert missing_reason.status_code == 422
    short_reason = await client.post(
        "/admin/operations/artifacts/cleanup",
        headers=admin,
        json={"reason": "x", "dry_run": True},
    )
    assert short_reason.status_code == 422


async def test_manifest_report_uses_exact_window_boundaries(db_session: AsyncSession) -> None:
    now = datetime.now(timezone.utc) + timedelta(days=3650)
    microsecond = timedelta(microseconds=1)
    # (size, created_at, expires_at, expected_state, expected_age, expected_growth_windows)
    cases = [
        (11, now - timedelta(hours=2), now, "expired", "under_1d", ("24h", "7d", "30d")),
        (
            12,
            now - timedelta(days=2),
            now + microsecond,
            "expiring_24h",
            "1_to_7d",
            ("7d", "30d"),
        ),
        (
            13,
            now - timedelta(days=7),
            now + timedelta(hours=24),
            "expiring_24h",
            "1_to_7d",
            ("7d", "30d"),
        ),
        (
            14,
            now - timedelta(days=7) - microsecond,
            now + timedelta(hours=24) + microsecond,
            "expiring_7d",
            "7_to_30d",
            ("30d",),
        ),
        (
            15,
            now - timedelta(days=30),
            now + timedelta(days=7),
            "expiring_7d",
            "7_to_30d",
            ("30d",),
        ),
        (
            16,
            now - timedelta(days=30) - microsecond,
            now + timedelta(days=7) + microsecond,
            "active",
            "over_30d",
            (),
        ),
        (
            17,
            now - timedelta(hours=24),
            now + timedelta(days=8),
            "active",
            "under_1d",
            ("24h", "7d", "30d"),
        ),
        (
            18,
            now - timedelta(hours=24) - microsecond,
            now + timedelta(days=8),
            "active",
            "1_to_7d",
            ("7d", "30d"),
        ),
    ]
    before = await artifact_lifecycle_service._manifest_report(db_session, now)
    for index, (size, created_at, expires_at, *_rest) in enumerate(cases):
        await _seed_manifest(
            db_session,
            key=f"{retention.PREFIX}tenant/pdf/boundary-{index}.pdf",
            size=size,
            created_at=created_at,
            expires_at=expires_at,
        )

    after = await artifact_lifecycle_service._manifest_report(db_session, now)
    expected_states = {key: {"count": 0, "bytes": 0} for key in artifact_lifecycle_service.MANIFEST_STATES}
    expected_ages = {key: {"count": 0, "bytes": 0} for key in artifact_lifecycle_service.MANIFEST_AGE_BUCKETS}
    expected_growth = {key: {"count": 0, "bytes": 0} for key in ("24h", "7d", "30d")}
    for size, _created_at, _expires_at, state, age, windows in cases:
        expected_states[state]["count"] += 1
        expected_states[state]["bytes"] += size
        expected_ages[age]["count"] += 1
        expected_ages[age]["bytes"] += size
        for window in windows:
            expected_growth[window]["count"] += 1
            expected_growth[window]["bytes"] += size

    assert after["total"]["count"] - before["total"]["count"] == len(cases)
    assert after["total"]["bytes"] - before["total"]["bytes"] == sum(case[0] for case in cases)
    for key in artifact_lifecycle_service.MANIFEST_STATES:
        assert after["states"][key]["count"] - before["states"][key]["count"] == expected_states[key]["count"]
        assert after["states"][key]["bytes"] - before["states"][key]["bytes"] == expected_states[key]["bytes"]
    for key in artifact_lifecycle_service.MANIFEST_AGE_BUCKETS:
        assert after["age_buckets"][key]["count"] - before["age_buckets"][key]["count"] == expected_ages[key]["count"]
        assert after["age_buckets"][key]["bytes"] - before["age_buckets"][key]["bytes"] == expected_ages[key]["bytes"]
    for key in ("24h", "7d", "30d"):
        assert after["growth"][f"added_{key}"]["count"] - before["growth"][f"added_{key}"]["count"] == expected_growth[key]["count"]
        assert after["growth"][f"added_{key}"]["bytes"] - before["growth"][f"added_{key}"]["bytes"] == expected_growth[key]["bytes"]

    created_values = [case[1].isoformat() for case in cases]
    oldest_values = [value for value in (before["oldest_created_at"], *created_values) if value]
    newest_values = [value for value in (before["newest_created_at"], *created_values) if value]
    assert after["oldest_created_at"] == min(oldest_values, key=datetime.fromisoformat)
    assert after["newest_created_at"] == max(newest_values, key=datetime.fromisoformat)


async def test_multiple_legal_holds_do_not_duplicate_counts_or_override_held_precedence(
    db_session: AsyncSession,
) -> None:
    now = datetime.now(timezone.utc)
    held_user_id, _email = await _create_user(db_session)
    held_manifest_key = f"{retention.PREFIX}tenant/pdf/multi-hold-manifest.pdf"
    held_unaccepted_key = f"{retention.PREFIX}tenant/pdf/multi-hold-unaccepted.pdf"
    before = await artifact_lifecycle_service._manifest_report(db_session, now)
    try:
        await _seed_hold(db_session, held_user_id)
        await _seed_hold(db_session, held_user_id)
        await _seed_manifest(
            db_session,
            key=held_manifest_key,
            size=700,
            created_at=now - timedelta(days=2),
            expires_at=now + timedelta(days=2),
            user_id=held_user_id,
            owner_kind="user",
        )
        await _seed_compilation(db_session, key=held_unaccepted_key, accepted=False, user_id=held_user_id)

        after = await artifact_lifecycle_service._manifest_report(db_session, now)
        assert (
            after["references"]["legal_hold_manifests"] - before["references"]["legal_hold_manifests"] == 1
        )
        assert (
            after["references"]["legal_hold_compilations"] - before["references"]["legal_hold_compilations"]
            == 1
        )
        assert (
            after["references"]["unaccepted_canonical_paths"] - before["references"]["unaccepted_canonical_paths"]
            == 1
        )

        objects = [
            _object(held_manifest_key, 700, age=timedelta(days=2)),
            _object(held_unaccepted_key, 800, age=timedelta(days=2)),
        ]
        page = await artifact_lifecycle_service._classified_page(db_session, objects, now=now)
        assert page["counts"]["legal_hold"] == {"count": 2, "bytes": 1500}
        assert page["counts"]["unaccepted_reference"] == {"count": 0, "bytes": 0}
        assert page["counts"]["referenced"] == {"count": 0, "bytes": 0}
        assert page["refusals"]["legal_hold"] == 2
    finally:
        await db_session.execute(
            delete(Compilation).where(
                or_(
                    Compilation.user_id == held_user_id,
                    Compilation.pdf_path == held_unaccepted_key,
                )
            )
        )
        await db_session.execute(
            delete(RenderArtifactManifest).where(RenderArtifactManifest.pdf_key == held_manifest_key)
        )
        await db_session.execute(delete(JobFinalization).where(JobFinalization.user_id == held_user_id))
        await db_session.commit()


async def test_telemetry_query_keeps_newest_20_per_action_across_interleaved_and_skewed_rows(
    db_session: AsyncSession,
) -> None:
    base = datetime.now(timezone.utc) + timedelta(hours=1)
    inserted_ids: list[str] = []
    try:
        for index in range(25):
            sweep_id = str(uuid.uuid4())
            manual_id = str(uuid.uuid4())
            inserted_ids.extend((sweep_id, manual_id))
            db_session.add_all(
                [
                    UsageAnalytics(
                        id=sweep_id,
                        action=retention.SWEEP_TELEMETRY_ACTION,
                        resource_type="render_artifact_gc",
                        event_metadata={"scanned": 1000 + index},
                        created_at=base - timedelta(seconds=2 * index),
                    ),
                    UsageAnalytics(
                        id=manual_id,
                        action=retention.MANUAL_CLEANUP_TELEMETRY_ACTION,
                        resource_type="render_artifact_gc",
                        event_metadata={"scanned": 2000 + index},
                        created_at=base - timedelta(seconds=2 * index + 1),
                    ),
                ]
            )
        await db_session.commit()

        rows = await artifact_lifecycle_service._telemetry_rows(
            db_session,
            (retention.SWEEP_TELEMETRY_ACTION, retention.MANUAL_CLEANUP_TELEMETRY_ACTION),
        )
        sweeps = rows[retention.SWEEP_TELEMETRY_ACTION]
        manual = rows[retention.MANUAL_CLEANUP_TELEMETRY_ACTION]
        assert [row.event_metadata["scanned"] for row in sweeps] == [1000 + index for index in range(20)]
        assert [row.event_metadata["scanned"] for row in manual] == [2000 + index for index in range(20)]

        extra_sweep_ids: list[str] = []
        for index in range(25):
            sweep_id = str(uuid.uuid4())
            extra_sweep_ids.append(sweep_id)
            inserted_ids.append(sweep_id)
            db_session.add(
                UsageAnalytics(
                    id=sweep_id,
                    action=retention.SWEEP_TELEMETRY_ACTION,
                    resource_type="render_artifact_gc",
                    event_metadata={"scanned": 3000 + index},
                    created_at=base + timedelta(seconds=2 * index + 2),
                )
            )
        await db_session.commit()

        rows = await artifact_lifecycle_service._telemetry_rows(
            db_session,
            (retention.SWEEP_TELEMETRY_ACTION, retention.MANUAL_CLEANUP_TELEMETRY_ACTION),
        )
        sweeps = rows[retention.SWEEP_TELEMETRY_ACTION]
        manual = rows[retention.MANUAL_CLEANUP_TELEMETRY_ACTION]
        assert [row.id for row in sweeps] == list(reversed(extra_sweep_ids[-20:]))
        assert [row.event_metadata["scanned"] for row in manual] == [2000 + index for index in range(20)]
    finally:
        if inserted_ids:
            await db_session.execute(delete(UsageAnalytics).where(UsageAnalytics.id.in_(inserted_ids)))
            await db_session.commit()


async def test_cleanup_offloads_delete_object_from_event_loop(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
) -> None:
    admin = await _headers(db_session, "admin")
    orphan = f"{retention.PREFIX}tenant/pdf/offloaded-delete.pdf"
    event_loop_thread = threading.get_ident()
    delete_calls: list[tuple[str, int]] = []

    def _delete(key: str) -> bool:
        delete_calls.append((key, threading.get_ident()))
        return True

    monkeypatch.setattr(retention, "storage_database_bound", lambda: True)
    monkeypatch.setattr(
        storage_service,
        "list_object_page",
        lambda *args, **kwargs: ([_object(orphan, 321, age=timedelta(days=2))], None),
    )
    monkeypatch.setattr(storage_service, "delete_object", _delete)

    response = await client.post(
        "/admin/operations/artifacts/cleanup",
        headers=admin,
        json={"reason": "Verify off-loop deletion", "dry_run": False, "confirm": True},
    )
    assert response.status_code == 200, response.text
    assert len(delete_calls) == 1
    called_key, called_thread = delete_calls[0]
    assert called_key == orphan
    assert called_thread != event_loop_thread
    assert response.json()["deleted"] == {"count": 1, "bytes": 321}


def _fake_classified_page(objects: list[dict]) -> dict:
    total_bytes = sum(int(item.get("size") or 0) for item in objects)
    return {
        "counts": {"orphan_candidate": {"count": len(objects), "bytes": total_bytes}},
        "age_buckets": {"1d_to_7d": {"count": len(objects), "bytes": total_bytes}},
        "candidates": [],
        "refusals": {},
    }


async def test_storage_report_prefetches_next_page_while_classifying_current(
    db_session: AsyncSession, monkeypatch
) -> None:
    page_one = [_object(f"{retention.PREFIX}tenant/pdf/prefetch-1.pdf", 10, age=timedelta(days=2))]
    page_two = [_object(f"{retention.PREFIX}tenant/pdf/prefetch-2.pdf", 20, age=timedelta(days=2))]
    next_listing_started = threading.Event()
    release_next_listing = threading.Event()
    calls: list[str | None] = []
    calls_lock = threading.Lock()
    overlap_observed: list[bool] = []

    def _list(prefix: str, *, cursor: str | None = None, limit: int | None = None):
        assert prefix == retention.PREFIX
        with calls_lock:
            calls.append(cursor)
        if cursor is None:
            return page_one, "cursor-1"
        if cursor == "cursor-1":
            next_listing_started.set()
            assert release_next_listing.wait(2), "prefetched listing was not released"
            return page_two, None
        raise AssertionError(f"unexpected cursor: {cursor}")

    async def _classify(db, objects, *, now):
        if objects is page_one:
            overlap_observed.append(await asyncio.to_thread(next_listing_started.wait, 2))
            release_next_listing.set()
        return _fake_classified_page(objects)

    monkeypatch.setattr(retention, "storage_database_bound", lambda: True)
    monkeypatch.setattr(storage_service, "list_object_page", _list)
    monkeypatch.setattr(artifact_lifecycle_service, "_classified_page", _classify)

    before_tasks = asyncio.all_tasks()
    result = await artifact_lifecycle_service._storage_report(db_session, datetime.now(timezone.utc))
    pending = asyncio.all_tasks() - before_tasks
    assert overlap_observed == [True]
    assert calls == [None, "cursor-1"]
    assert pending == set()
    assert result["status"] == "ok"
    assert result["complete"] is True
    assert result["pages_scanned"] == 2
    assert result["scanned"] == {"count": 2, "bytes": 30}
    assert result["states"]["orphan_candidate"] == {"count": 2, "bytes": 30}


async def test_storage_report_prefetch_failure_withholds_report_and_leaves_no_pending_task(
    db_session: AsyncSession, monkeypatch
) -> None:
    page_one = [_object(f"{retention.PREFIX}tenant/pdf/prefetch-fail-1.pdf", 10, age=timedelta(days=2))]
    next_listing_started = threading.Event()
    release_next_listing = threading.Event()
    overlap_observed: list[bool] = []

    def _list(prefix: str, *, cursor: str | None = None, limit: int | None = None):
        if cursor is None:
            return page_one, "cursor-1"
        next_listing_started.set()
        release_next_listing.wait(2)
        raise RuntimeError("next page listing failed")

    async def _classify(db, objects, *, now):
        overlap_observed.append(await asyncio.to_thread(next_listing_started.wait, 2))
        release_next_listing.set()
        return _fake_classified_page(objects)

    monkeypatch.setattr(retention, "storage_database_bound", lambda: True)
    monkeypatch.setattr(storage_service, "list_object_page", _list)
    monkeypatch.setattr(artifact_lifecycle_service, "_classified_page", _classify)

    before_tasks = asyncio.all_tasks()
    result = await artifact_lifecycle_service._storage_report(db_session, datetime.now(timezone.utc))
    pending = asyncio.all_tasks() - before_tasks
    assert overlap_observed == [True]
    assert pending == set()
    assert result["status"] == "refused"
    assert result["detail"] == "Object storage listing failed; orphan status is withheld."
    assert result["scanned"] == {"count": 0, "bytes": 0}


async def test_storage_report_classification_failure_cancels_prefetch_and_leaves_no_pending_task(
    db_session: AsyncSession, monkeypatch
) -> None:
    page_one = [_object(f"{retention.PREFIX}tenant/pdf/prefetch-cancel-1.pdf", 10, age=timedelta(days=2))]
    page_two = [_object(f"{retention.PREFIX}tenant/pdf/prefetch-cancel-2.pdf", 20, age=timedelta(days=2))]
    next_listing_started = threading.Event()
    release_next_listing = threading.Event()
    next_listing_finished = threading.Event()

    def _list(prefix: str, *, cursor: str | None = None, limit: int | None = None):
        if cursor is None:
            return page_one, "cursor-1"
        next_listing_started.set()
        release_next_listing.wait(2)
        next_listing_finished.set()
        return page_two, None

    async def _classify(db, objects, *, now):
        assert await asyncio.to_thread(next_listing_started.wait, 2)
        raise RuntimeError("classification failed")

    monkeypatch.setattr(retention, "storage_database_bound", lambda: True)
    monkeypatch.setattr(storage_service, "list_object_page", _list)
    monkeypatch.setattr(artifact_lifecycle_service, "_classified_page", _classify)

    before_tasks = asyncio.all_tasks()
    result = await artifact_lifecycle_service._storage_report(db_session, datetime.now(timezone.utc))
    pending = asyncio.all_tasks() - before_tasks
    release_next_listing.set()
    await asyncio.to_thread(next_listing_finished.wait, 2)
    assert pending == set()
    assert result["status"] == "refused"
    assert result["detail"] == "Object storage listing failed; orphan status is withheld."
    assert result["scanned"] == {"count": 0, "bytes": 0}


async def test_storage_report_cancellation_cancels_prefetch_and_leaves_no_pending_task(
    db_session: AsyncSession, monkeypatch
) -> None:
    page_one = [_object(f"{retention.PREFIX}tenant/pdf/prefetch-outer-cancel-1.pdf", 10, age=timedelta(days=2))]
    next_listing_started = threading.Event()
    release_next_listing = threading.Event()
    next_listing_finished = threading.Event()
    classification_ready = threading.Event()

    def _list(prefix: str, *, cursor: str | None = None, limit: int | None = None):
        if cursor is None:
            return page_one, "cursor-1"
        next_listing_started.set()
        release_next_listing.wait(2)
        next_listing_finished.set()
        return [], None

    async def _classify(db, objects, *, now):
        assert await asyncio.to_thread(next_listing_started.wait, 2)
        classification_ready.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(retention, "storage_database_bound", lambda: True)
    monkeypatch.setattr(storage_service, "list_object_page", _list)
    monkeypatch.setattr(artifact_lifecycle_service, "_classified_page", _classify)

    before_tasks = asyncio.all_tasks()
    task = asyncio.create_task(
        artifact_lifecycle_service._storage_report(db_session, datetime.now(timezone.utc))
    )
    pending: set[asyncio.Task] = set()
    try:
        assert await asyncio.to_thread(classification_ready.wait, 2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("storage report should have been cancelled")
        pending = asyncio.all_tasks() - before_tasks
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        release_next_listing.set()
        await asyncio.to_thread(next_listing_finished.wait, 2)
    assert pending == set()
