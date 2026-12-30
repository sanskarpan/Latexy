"""Active legal holds take precedence over deletion/cleanup paths (#2142)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import models
from app.services import (
    feature_flag_service as feature_flag_module,
)
from app.services import (
    history_retention_service,
    legal_service,
    storage_service,
)
from app.services.render_engine import retention
from app.services.resume_engine.pdf_imports import purge_expired_imports
from app.workers.auto_save_worker import _do_auto_save
from app.workers.finalization_arbiter import purge_expired_finalizations


async def _create_user(db: AsyncSession, *, role: str = "user") -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, :name, :role, true, 'free', 'active', false)"
        ),
        {
            "id": user_id,
            "email": f"hold_{user_id.replace('-', '')}@example.com",
            "name": "Hold Fixture",
            "role": role,
        },
    )
    await db.commit()
    return user_id


async def _headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"hold_sess_{uuid.uuid4().hex}"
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


async def _place_hold(db: AsyncSession, user_id: str) -> str:
    case = models.LegalCase(
        id=str(uuid.uuid4()),
        case_number=f"HOLD-{uuid.uuid4().hex[:12]}",
        title="Hold precedence fixture",
        created_by="test-system",
    )
    db.add(case)
    await db.flush()
    hold = models.GdprLegalHold(
        id=str(uuid.uuid4()),
        case_id=case.id,
        user_id=user_id,
        scope_type="user",
        scope_id=user_id,
        active=True,
        reason="Hold precedence fixture",
        placed_by="test-system",
    )
    db.add(hold)
    await db.commit()
    return hold.id


async def _seed_resume_and_optimization(
    db: AsyncSession, user_id: str, *, age_days: int
) -> tuple[str, str]:
    resume_id = str(uuid.uuid4())
    optimization_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO resumes (id, user_id, title, latex_content) "
            "VALUES (:rid, :uid, 'Hold resume', 'source')"
        ),
        {"rid": resume_id, "uid": user_id},
    )
    await db.execute(
        text(
            "INSERT INTO optimizations "
            "(id, user_id, resume_id, job_description, original_latex, optimized_latex, "
            "provider, model, ats_score, created_at) "
            "VALUES (:oid, :uid, :rid, 'job', 'old', 'new', 'openai', 'gpt-4o', 80, :created)"
        ),
        {
            "oid": optimization_id,
            "uid": user_id,
            "rid": resume_id,
            "created": datetime.now(timezone.utc) - timedelta(days=age_days),
        },
    )
    await db.commit()
    return resume_id, optimization_id


async def test_held_helpers_and_account_delete_preview(client: AsyncClient, db_session: AsyncSession):
    held_id = await _create_user(db_session)
    free_id = await _create_user(db_session)
    hold_id = await _place_hold(db_session, held_id)

    assert await legal_service.is_user_held(db_session, held_id) is True
    assert await legal_service.is_user_held(db_session, free_id) is False
    with pytest.raises(Exception) as exc:
        await legal_service.assert_user_not_held(db_session, held_id)
    assert getattr(exc.value, "status_code", None) == 409
    assert exc.value.detail["code"] == "legal_hold"
    await legal_service.assert_user_not_held(db_session, free_id)

    # Subquery selects held owners for bulk retention queries.
    result = await db_session.execute(legal_service.active_held_users_subquery())
    assert held_id in {str(value) for value in result.scalars().all()}

    await client.post(
        f"/legal/holds/{hold_id}/release",
        json={"reason": "Release fixture hold"},
        headers=await _headers(db_session, await _legal_id(db_session)),
    )
    assert await legal_service.is_user_held(db_session, held_id) is False


async def _legal_id(db: AsyncSession) -> str:
    return await _create_user(db, role="legal")


async def test_history_finalization_and_pdf_purges_skip_held_owners(
    db_session: AsyncSession,
):
    held_id = await _create_user(db_session)
    free_id = await _create_user(db_session)
    await _place_hold(db_session, held_id)
    await _seed_resume_and_optimization(db_session, held_id, age_days=5)
    await _seed_resume_and_optimization(db_session, free_id, age_days=5)

    deadline = datetime.now(timezone.utc)
    assert (
        await history_retention_service.purge_user_history(
            db_session, user_id=held_id, plan_id="free", now=deadline
        )
        == 0
    )
    assert (
        await history_retention_service.purge_user_history(
            db_session, user_id=free_id, plan_id="free", now=deadline
        )
        == 1
    )
    result = await history_retention_service.purge_expired_history(
        db_session,
        now=deadline,
        only_user_ids=[held_id],
        user_limit=10,
    )
    assert result["deleted"] == 0
    await db_session.commit()
    assert (
        await db_session.scalar(
            text("SELECT count(*) FROM optimizations WHERE user_id = :uid"),
            {"uid": held_id},
        )
        == 1
    )

    past = datetime.now(timezone.utc) - timedelta(hours=2)
    held_job = f"hold_held_{uuid.uuid4().hex}"
    free_job = f"hold_free_{uuid.uuid4().hex}"
    db_session.add_all(
        [
            models.JobFinalization(
                id=str(uuid.uuid4()),
                job_id=held_job,
                user_id=held_id,
                owner_token="owner",
                owner_epoch=1,
                state="completed",
                expires_at=past,
            ),
            models.JobFinalization(
                id=str(uuid.uuid4()),
                job_id=free_job,
                user_id=free_id,
                owner_token="owner",
                owner_epoch=1,
                state="completed",
                expires_at=past,
            ),
        ]
    )
    await db_session.commit()
    deleted = await purge_expired_finalizations(db_session)
    await db_session.commit()
    assert deleted >= 1
    remaining_jobs = {
        row[0]
        for row in (
            await db_session.execute(
                text("SELECT job_id FROM job_finalizations WHERE job_id IN (:a, :b)"),
                {"a": held_job, "b": free_job},
            )
        ).all()
    }
    assert held_job in remaining_jobs
    assert free_job not in remaining_jobs

    held_import_id = str(uuid.uuid4())
    free_import_id = str(uuid.uuid4())
    for import_id, owner in ((held_import_id, held_id), (free_import_id, free_id)):
        db_session.add(
            models.ResumePdfImport(
                id=import_id,
                user_id=owner,
                resume_id=None,
                filename="expired.pdf",
                source_sha256="a" * 64,
                size_bytes=len(b"%PDF-1.4 test"),
                original_pdf=b"%PDF-1.4 test",
                structured_seed={},
                extraction_status="pending",
                expires_at=past,
            )
        )
    await db_session.commit()
    purged = await purge_expired_imports(db_session, limit=500)
    await db_session.commit()
    assert purged >= 1
    remaining_imports = {
        str(row[0])
        for row in (
            await db_session.execute(
                text("SELECT id FROM resume_pdf_imports WHERE id IN (:a, :b)"),
                {"a": held_import_id, "b": free_import_id},
            )
        ).all()
    }
    assert held_import_id in remaining_imports
    assert free_import_id not in remaining_imports


async def test_render_sweep_protects_held_manifest_and_compilation_owner(
    db_session: AsyncSession,
    db_session_factory,
    monkeypatch: pytest.MonkeyPatch,
):
    held_id = await _create_user(db_session)
    await _place_hold(db_session, held_id)
    past = datetime.now(timezone.utc) - timedelta(hours=2)
    future = datetime.now(timezone.utc) + timedelta(hours=6)

    held_job = f"hold_art_held_{uuid.uuid4().hex}"
    free_job = f"hold_art_free_{uuid.uuid4().hex}"
    held_pdf_key = f"{retention.PREFIX}pdf/held-{uuid.uuid4().hex}.pdf"
    free_pdf_key = f"{retention.PREFIX}pdf/free-{uuid.uuid4().hex}.pdf"
    held_manifest_key = f"{retention.PREFIX}held-{uuid.uuid4().hex}/manifests/held.json"
    free_manifest_key = f"{retention.PREFIX}free-{uuid.uuid4().hex}/manifests/free.json"
    held_artifact_id = uuid.uuid4().hex + uuid.uuid4().hex
    free_artifact_id = uuid.uuid4().hex + uuid.uuid4().hex
    held_artifact_id = held_artifact_id[:64]
    free_artifact_id = free_artifact_id[:64]
    db_session.add_all(
        [
            models.JobFinalization(
                id=str(uuid.uuid4()),
                job_id=held_job,
                user_id=held_id,
                owner_token="owner",
                owner_epoch=1,
                state="completed",
                expires_at=future,
            ),
            models.JobFinalization(
                id=str(uuid.uuid4()),
                job_id=free_job,
                user_id=None,
                owner_token="owner",
                owner_epoch=1,
                state="completed",
                expires_at=past,
            ),
        ]
    )
    await db_session.flush()
    db_session.add_all(
        [
            models.RenderArtifactManifest(
                artifact_id=held_artifact_id,
                job_id=held_job,
                owner_epoch=1,
                owner_token_sha256="b" * 64,
                owner_scope_kind="user",
                manifest_key=held_manifest_key,
                pdf_key=held_pdf_key,
                payload={"pdf": {"key": held_pdf_key, "size": 10}, "synctex": None, "geometry": None},
                created_at=past - timedelta(days=1),
                expires_at=past,
            ),
            models.RenderArtifactManifest(
                artifact_id=free_artifact_id,
                job_id=free_job,
                owner_epoch=1,
                owner_token_sha256="c" * 64,
                owner_scope_kind="device",
                manifest_key=free_manifest_key,
                pdf_key=free_pdf_key,
                payload={"pdf": {"key": free_pdf_key, "size": 10}, "synctex": None, "geometry": None},
                created_at=past - timedelta(days=1),
                expires_at=past,
            ),
        ]
    )
    await db_session.commit()

    objects = [
        {"key": held_pdf_key, "size": 10, "last_modified": past},
        {"key": free_pdf_key, "size": 10, "last_modified": past},
    ]
    deleted: list[str] = []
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

    await retention.sweep_artifacts(factory=db_session_factory)
    assert held_pdf_key not in deleted
    assert free_pdf_key in deleted
    remaining_manifests = {
        str(row[0])
        for row in (
            await db_session.execute(
                text("SELECT artifact_id FROM render_artifact_manifests WHERE artifact_id IN (:a, :b)"),
                {"a": held_artifact_id, "b": free_artifact_id},
            )
        ).all()
    }
    assert held_artifact_id in remaining_manifests
    assert free_artifact_id not in remaining_manifests


async def test_self_service_deletes_blocked_while_credentials_remain_revocable(
    client: AsyncClient, db_session: AsyncSession
):
    user_id = await _create_user(db_session)
    await _place_hold(db_session, user_id)
    headers = await _headers(db_session, user_id)
    resume_id = str(uuid.uuid4())
    db_session.add(
        models.Resume(
            id=resume_id,
            user_id=user_id,
            title="Held resume",
            latex_content="content",
        )
    )
    api_key_id = str(uuid.uuid4())
    db_session.add(
        models.UserAPIKey(
            id=api_key_id,
            user_id=user_id,
            provider="openai",
            encrypted_key="encrypted",
            key_name="fixture",
        )
    )
    await db_session.commit()

    blocked = await client.delete(f"/resumes/{resume_id}", headers=headers)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "legal_hold"
    assert await db_session.get(models.Resume, resume_id) is not None

    # Credential revocation remains allowed while a hold is active.
    revoked = await client.delete(f"/byok/api-keys/{api_key_id}", headers=headers)
    assert revoked.status_code == 200, revoked.text
    remaining_keys = await db_session.scalar(
        text("SELECT count(*) FROM user_api_keys WHERE id = :id"), {"id": api_key_id}
    )
    assert remaining_keys == 0


async def test_legal_hold_blocks_outcome_delete_digilocker_unlink_and_autosave_pruning(
    client: AsyncClient, db_session: AsyncSession, db_session_factory
):
    user_id = await _create_user(db_session)
    headers = await _headers(db_session, user_id)
    app_response = await client.post(
        "/tracker/applications",
        json={"company_name": "Held Co", "role_title": "Engineer"},
        headers=headers,
    )
    assert app_response.status_code == 201, app_response.text
    app_id = app_response.json()["id"]
    event_id = str(uuid.uuid4())
    db_session.add(
        models.ApplicationOutcomeEvent(
            id=event_id,
            application_id=app_id,
            user_id=user_id,
            source="candidate",
            event="rejected",
            occurred_at=datetime.now(timezone.utc),
        )
    )
    db_session.add(
        models.IdentityVerification(
            user_id=user_id,
            provider="digilocker",
            issuer="https://digilocker.meripehchaan.gov.in",
            subject_hash=(uuid.uuid4().hex * 2)[:64],
            assurance_level="digilocker_oidc",
        )
    )
    resume_id = str(uuid.uuid4())
    db_session.add(
        models.Resume(
            id=resume_id,
            user_id=user_id,
            title="Held auto-save resume",
            latex_content="source",
        )
    )
    now = datetime.now(timezone.utc)
    for index in range(21):
        db_session.add(
            models.Optimization(
                id=str(uuid.uuid4()),
                user_id=user_id,
                resume_id=resume_id,
                job_description="",
                original_latex=f"old-{index}",
                optimized_latex=f"old-{index}",
                provider="auto_save",
                model="auto",
                is_checkpoint=True,
                is_auto_save=True,
                created_at=now - timedelta(minutes=30 + index),
            )
        )
    await db_session.execute(
        text("UPDATE feature_flags SET enabled = true WHERE key = :key"),
        {"key": "tracker_candidate_outcomes"},
    )
    await db_session.commit()
    feature_flag_module._cache.pop("tracker_candidate_outcomes", None)
    await _place_hold(db_session, user_id)
    try:
        blocked_outcome = await client.delete(
            f"/tracker/applications/{app_id}/outcomes/{event_id}",
            headers=headers,
        )
        assert blocked_outcome.status_code == 409, blocked_outcome.text
        assert blocked_outcome.json()["detail"]["code"] == "legal_hold"
        assert await db_session.get(models.ApplicationOutcomeEvent, event_id) is not None

        blocked_unlink = await client.delete("/identity/digilocker", headers=headers)
        assert blocked_unlink.status_code == 409, blocked_unlink.text
        assert blocked_unlink.json()["detail"]["code"] == "legal_hold"
        assert await db_session.get(models.IdentityVerification, user_id) is not None

        await _do_auto_save(
            resume_id,
            user_id,
            "new auto-save content",
            session_factory=db_session_factory,
        )
        await db_session.rollback()
        count = await db_session.scalar(
            text(
                "SELECT count(*) FROM optimizations "
                "WHERE resume_id = :rid AND is_auto_save = true"
            ),
            {"rid": resume_id},
        )
        assert int(count or 0) == 22
    finally:
        await db_session.execute(
            text("UPDATE feature_flags SET enabled = false WHERE key = :key"),
            {"key": "tracker_candidate_outcomes"},
        )
        await db_session.commit()
        feature_flag_module._cache.pop("tracker_candidate_outcomes", None)


async def test_multi_case_holds_release_independently(
    client: AsyncClient, db_session: AsyncSession
):
    user_id = await _create_user(db_session)
    legal_id = await _create_user(db_session, role="legal")
    legal_headers = await _headers(db_session, legal_id)
    case_ids = []
    hold_ids = []
    for index in range(2):
        case = await client.post(
            "/legal/cases",
            json={
                "case_number": f"MULTI-{uuid.uuid4().hex[:10]}",
                "title": f"Multi-case hold {index}",
            },
            headers=legal_headers,
        )
        assert case.status_code == 201, case.text
        case_ids.append(case.json()["id"])
        hold = await client.post(
            f"/legal/cases/{case_ids[-1]}/holds",
            json={"scope_type": "user", "scope_id": user_id, "reason": "Multi-case hold"},
            headers=legal_headers,
        )
        assert hold.status_code == 201, hold.text
        hold_ids.append(hold.json()["id"])

    assert await legal_service.is_user_held(db_session, user_id) is True
    first_release = await client.post(
        f"/legal/holds/{hold_ids[0]}/release",
        json={"reason": "First case concluded"},
        headers=legal_headers,
    )
    assert first_release.status_code == 200, first_release.text
    # The second case still holds the user.
    assert await legal_service.is_user_held(db_session, user_id) is True
    second_release = await client.post(
        f"/legal/holds/{hold_ids[1]}/release",
        json={"reason": "Second case concluded"},
        headers=legal_headers,
    )
    assert second_release.status_code == 200, second_release.text
    assert await legal_service.is_user_held(db_session, user_id) is False
