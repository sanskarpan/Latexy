"""Academic CV and publication adoption funnel: instrumentation, report, suppression, privacy."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import UsageAnalytics
from app.services.publications_service import OrcidNotFoundError, Publication

SECRET_RESUME_TITLE = "SECRET_ACADEMIC_RESUME_TITLE_2147"
SECRET_RESUME_LATEX = "SECRET_ACADEMIC_LATEX_BODY_2147"
SECRET_PUBLICATION_TITLE = "SECRET_PUBLICATION_TITLE_2147"
SECRET_PUBLICATION_AUTHOR = "SECRET_PUBLICATION_AUTHOR_2147"

_CREATED_EVENT_IDS: list[str] = []


async def _create_user(
    db: AsyncSession,
    *,
    plan: str,
    role: str = "user",
    created_at: datetime | None = None,
) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, created_at) "
            "VALUES (:id, :email, 'Academic Funnel User', :role, true, :plan, 'active', false, :created)"
        ),
        {
            "id": user_id,
            "email": f"test_acad_funnel_{uuid.uuid4().hex}@example.com",
            "role": role,
            "plan": plan,
            "created": created_at or datetime.now(timezone.utc),
        },
    )
    await db.commit()
    return user_id


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_acad_{uuid.uuid4().hex}"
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


async def _admin_headers(db: AsyncSession) -> dict[str, str]:
    admin_plan = f"acad_admin_{uuid.uuid4().hex[:6]}"
    user_id = await _create_user(db, plan=admin_plan, role="admin")
    return await _session_headers(db, user_id)


async def _create_template(
    db: AsyncSession,
    *,
    category: str,
    name: str,
) -> str:
    template_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO resume_templates "
            "(id, name, description, category, latex_content, is_active, sort_order, document_type) "
            "VALUES (:id, :name, 'Funnel fixture template', :category, '\\\\documentclass{article}', "
            "true, 0, :document_type)"
        ),
        {
            "id": template_id,
            "name": name,
            "category": category,
            "document_type": "academic_cv" if category == "academic" else "resume",
        },
    )
    await db.commit()
    return template_id


async def _create_resume(
    db: AsyncSession,
    *,
    user_id: str,
    document_type: str = "academic_cv",
    parent_resume_id: str | None = None,
    selected_template_id: str | None = None,
    created_at: datetime | None = None,
    title: str = SECRET_RESUME_TITLE,
    latex_content: str = SECRET_RESUME_LATEX,
) -> str:
    resume_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO resumes "
            "(id, user_id, title, latex_content, metadata, document_type, parent_resume_id, "
            "selected_template_id, created_at, updated_at) "
            "VALUES (:id, :uid, :title, :latex, CAST(:metadata AS jsonb), :document_type, "
            ":parent, :template, :created, :created)"
        ),
        {
            "id": resume_id,
            "uid": user_id,
            "title": title,
            "latex": latex_content,
            "metadata": json.dumps({}),
            "document_type": document_type,
            "parent": parent_resume_id,
            "template": selected_template_id,
            "created": created_at or datetime.now(timezone.utc),
        },
    )
    await db.commit()
    return resume_id


async def _seed_event(
    db: AsyncSession,
    user_id: str | None,
    *,
    action: str,
    metadata: dict | None = None,
    created_at: datetime | None = None,
) -> str:
    event_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO usage_analytics "
            "(id, user_id, action, resource_type, event_metadata, created_at) "
            "VALUES (:id, :uid, :action, 'academic_funnel', CAST(:metadata AS jsonb), :created)"
        ),
        {
            "id": event_id,
            "uid": user_id,
            "action": action,
            "metadata": json.dumps(metadata) if metadata is not None else None,
            "created": created_at or datetime.now(timezone.utc),
        },
    )
    await db.commit()
    _CREATED_EVENT_IDS.append(event_id)
    return event_id


async def _seed_optimization(
    db: AsyncSession,
    *,
    user_id: str,
    resume_id: str,
    created_at: datetime | None = None,
) -> None:
    await db.execute(
        text(
            "INSERT INTO optimizations "
            "(id, user_id, resume_id, job_description, original_latex, optimized_latex, "
            "provider, model, tokens_used, created_at) "
            "VALUES (:id, :uid, :resume, 'SECRET_JOB_DESCRIPTION_2147', 'a', 'b', "
            "'openai', 'gpt-4o-mini', 10, :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "resume": resume_id,
            "created": created_at or datetime.now(timezone.utc),
        },
    )
    await db.commit()


async def _seed_compilation(
    db: AsyncSession,
    *,
    user_id: str,
    resume_id: str,
    status: str,
    created_at: datetime | None = None,
) -> None:
    await db.execute(
        text(
            "INSERT INTO compilations (id, user_id, resume_id, job_id, status, created_at) "
            "VALUES (:id, :uid, :resume, :job, :status, :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "resume": resume_id,
            "job": f"acad_funnel_job_{uuid.uuid4().hex}",
            "status": status,
            "created": created_at or datetime.now(timezone.utc),
        },
    )
    await db.commit()


async def _safe_execute(db: AsyncSession, statement, params: dict | None = None) -> None:
    try:
        await db.execute(statement, params or {})
        await db.commit()
    except Exception:
        await db.rollback()


async def _cleanup(
    db: AsyncSession,
    *,
    user_ids: list[str],
    template_ids: list[str],
) -> None:
    event_ids = list(dict.fromkeys(_CREATED_EVENT_IDS))
    _CREATED_EVENT_IDS.clear()
    await _safe_execute(db, text("DELETE FROM session WHERE token LIKE 'test_sess_acad_%'"))
    if event_ids:
        await _safe_execute(
            db,
            text("DELETE FROM usage_analytics WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": event_ids},
        )
    if user_ids:
        await _safe_execute(
            db,
            text("DELETE FROM usage_analytics WHERE user_id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": user_ids},
        )
        await _safe_execute(
            db,
            text("DELETE FROM optimizations WHERE user_id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": user_ids},
        )
        await _safe_execute(
            db,
            text("DELETE FROM compilations WHERE user_id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": user_ids},
        )
        await _safe_execute(
            db,
            text("DELETE FROM resumes WHERE user_id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": user_ids},
        )
    if template_ids:
        await _safe_execute(
            db,
            text("DELETE FROM resume_templates WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": template_ids},
        )
    if user_ids:
        await _safe_execute(
            db,
            text("DELETE FROM users WHERE id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": user_ids},
        )


def _stage(body: dict, key: str) -> dict:
    return next(stage for stage in body["funnel"] if stage["key"] == key)


class TestAcademicFunnelReport:
    async def test_funnel_counts_breakdown_suppression_period_and_privacy(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        plan = f"acad_funnel_{uuid.uuid4().hex[:6]}"
        now = datetime.now(timezone.utc)
        user_ids: list[str] = []
        template_ids: list[str] = []
        try:
            academic_template = await _create_template(db_session, category="academic", name="Funnel Academic Template")
            software_template = await _create_template(
                db_session, category="software_engineering", name="Funnel Software Template"
            )
            creative_template = await _create_template(db_session, category="creative", name="Funnel Creative Template")
            template_ids = [academic_template, software_template, creative_template]

            academic_users = [await _create_user(db_session, plan=plan, created_at=now) for _ in range(6)]
            software_users = [await _create_user(db_session, plan=plan, created_at=now) for _ in range(5)]
            creative_users = [await _create_user(db_session, plan=plan, created_at=now) for _ in range(1)]
            user_ids = [*academic_users, *software_users, *creative_users]

            academic_parents: list[str] = []
            for user_id in academic_users:
                parent_id = await _create_resume(
                    db_session,
                    user_id=user_id,
                    document_type="academic_cv",
                    selected_template_id=academic_template,
                    created_at=now,
                )
                academic_parents.append(parent_id)
            for user_id in software_users:
                await _create_resume(
                    db_session,
                    user_id=user_id,
                    document_type="academic_cv",
                    selected_template_id=software_template,
                    created_at=now,
                )
            for user_id in creative_users:
                await _create_resume(
                    db_session,
                    user_id=user_id,
                    document_type="academic_cv",
                    selected_template_id=creative_template,
                    created_at=now,
                )

            # Out-of-period rows must not contribute to a 30-day report. Keep
            # five old accounts so the old-only window still clears the privacy
            # floor and can be asserted as zero rather than withheld.
            old_users = [
                await _create_user(
                    db_session,
                    plan=plan,
                    created_at=now - timedelta(days=90),
                )
                for _ in range(5)
            ]
            user_ids.extend(old_users)
            old_user = old_users[0]
            old_resume_id = await _create_resume(
                db_session,
                user_id=old_user,
                document_type="academic_cv",
                selected_template_id=academic_template,
                created_at=now - timedelta(days=60),
            )
            await _seed_event(
                db_session,
                old_user,
                action="academic_cv_detected",
                metadata={"resume_id": old_resume_id},
                created_at=now - timedelta(days=60),
            )
            # Old users are created before end_at so they are in the audience,
            # but their activity is outside the 30-day period.
            audience_users = 17

            variants: list[str] = []
            for index, (user_id, parent_id) in enumerate(zip(academic_users, academic_parents, strict=True)):
                await _seed_event(
                    db_session,
                    user_id,
                    action="academic_cv_detected",
                    metadata={
                        "resume_id": parent_id,
                        "publication_title": SECRET_PUBLICATION_TITLE,
                        "authors": [SECRET_PUBLICATION_AUTHOR],
                    },
                    created_at=now - timedelta(minutes=50 - index),
                )
                variant_id = await _create_resume(
                    db_session,
                    user_id=user_id,
                    document_type="resume",
                    parent_resume_id=parent_id,
                    selected_template_id=academic_template,
                    created_at=now - timedelta(minutes=40 - index),
                )
                variants.append(variant_id)
                await _seed_event(
                    db_session,
                    user_id,
                    action="academic_cv_converted",
                    metadata={
                        "parent_resume_id": parent_id,
                        "variant_resume_id": variant_id,
                        "target_industry": "tech",
                        "confidence": 0.9,
                        "forced": index < 2,
                        "publication_title": SECRET_PUBLICATION_TITLE,
                        "orcid_id": "0000-0002-1825-0097",
                    },
                    created_at=now - timedelta(minutes=35 - index),
                )

            # Repeated page fetches for the same resume/user must not inflate
            # the deduplicated detection-hit count.
            await _seed_event(
                db_session,
                academic_users[0],
                action="academic_cv_detected",
                metadata={"resume_id": academic_parents[0]},
                created_at=now,
            )

            for index, user_id in enumerate(academic_users[:5]):
                await _seed_event(
                    db_session,
                    user_id,
                    action="orcid_import_succeeded",
                    metadata={
                        "surface": "publications",
                        "publication_count": 2,
                        "publication_title": SECRET_PUBLICATION_TITLE,
                        "authors": [SECRET_PUBLICATION_AUTHOR],
                        "orcid_id": "0000-0002-1825-0097",
                    },
                    created_at=now - timedelta(minutes=20 - index),
                )
                await _seed_event(
                    db_session,
                    user_id,
                    action="publication_inserted",
                    metadata={
                        "surface": "publications",
                        "publication_count": index + 1,
                        "publication_title": SECRET_PUBLICATION_TITLE,
                    },
                    created_at=now - timedelta(minutes=15 - index),
                )
            for index, user_id in enumerate(academic_users[:3]):
                await _seed_event(
                    db_session,
                    user_id,
                    action="orcid_import_failed",
                    metadata={
                        "surface": "publications" if index < 2 else "references",
                        "reason": "not_found",
                        "orcid_id": "0000-0002-1825-0097",
                    },
                    created_at=now - timedelta(minutes=10 - index),
                )

            await _seed_optimization(db_session, user_id=academic_users[0], resume_id=variants[0], created_at=now)
            await _seed_optimization(db_session, user_id=academic_users[1], resume_id=variants[1], created_at=now)
            await _seed_optimization(db_session, user_id=academic_users[2], resume_id=variants[2], created_at=now)
            await _seed_compilation(
                db_session,
                user_id=academic_users[0],
                resume_id=variants[0],
                status="completed",
                created_at=now,
            )
            await _seed_compilation(
                db_session,
                user_id=academic_users[1],
                resume_id=variants[1],
                status="completed",
                created_at=now,
            )
            await _seed_compilation(
                db_session,
                user_id=academic_users[2],
                resume_id=variants[2],
                status="failed",
                created_at=now,
            )
            await _seed_event(
                db_session,
                None,
                action="publication_inserted",
                metadata={"surface": "publications", "publication_count": 1},
                created_at=now,
            )

            headers = await _admin_headers(db_session)
            response = await client.get(
                f"/admin/analytics/academic-funnel?days=30&plan={plan}",
                headers=headers,
            )
            assert response.status_code == 200, response.text
            payload = response.text
            for secret in (
                SECRET_RESUME_TITLE,
                SECRET_RESUME_LATEX,
                SECRET_PUBLICATION_TITLE,
                SECRET_PUBLICATION_AUTHOR,
                "0000-0002-1825-0097",
            ):
                assert secret not in payload
            for user_id in user_ids:
                assert user_id not in payload
            assert "user_id" not in payload
            assert "resume_id" not in payload
            assert "event_metadata" not in payload

            body = response.json()
            assert body["audience_users"] == audience_users
            assert body["suppressed"] is False
            assert body["privacy"]["aggregate_only"] is True
            assert body["privacy"]["per_user_rows"] is False
            assert body["privacy"]["publication_content_read"] is False
            assert body["privacy"]["orcid_identifiers_read"] is False

            assert _stage(body, "academic_cv_creates")["count"] == 12
            assert _stage(body, "academic_cv_creates")["users"] == 12
            assert _stage(body, "detection_hits")["count"] == 6
            assert _stage(body, "detection_hits")["users"] == 6
            assert _stage(body, "conversions")["count"] == 6
            assert _stage(body, "conversions")["users"] == 6
            assert _stage(body, "conversions")["forced_count"] is None
            assert _stage(body, "conversions")["forced_users"] is None
            assert _stage(body, "conversions")["forced_suppressed"] is True
            assert _stage(body, "orcid_imports")["count"] == 5
            assert _stage(body, "orcid_imports")["users"] == 5
            assert _stage(body, "publication_inserts")["count"] == 5
            assert _stage(body, "publication_inserts")["users"] == 5

            assert body["orcid"]["imports"] == 5
            assert body["orcid"]["import_users"] == 5
            assert body["orcid"]["failed_fetches"] is None
            assert body["orcid"]["failed_fetch_users"] is None
            assert body["orcid"]["failure_rate"] is None
            assert body["orcid"]["suppressed"] is True
            assert set(body["orcid"]["suppressed_fields"]) == {
                "failed_fetches",
                "failed_fetch_users",
                "failure_rate",
            }

            post = body["post_conversion"]
            assert post["converted_variants"] == 6
            assert post["converted_users"] == 6
            assert post["variants_optimized"] is None
            assert post["variants_optimized_users"] is None
            assert post["variants_compiled"] is None
            assert post["variants_compiled_users"] is None
            assert post["variants_with_failed_compile"] is None
            assert post["optimization_rate"] is None
            assert post["compile_success_rate"] is None
            assert post["suppressed"] is True
            assert set(post["suppressed_fields"]) == {
                "variants_optimized",
                "variants_optimized_users",
                "variants_compiled",
                "variants_compiled_users",
                "variants_with_failed_compile",
                "optimization_rate",
                "compile_success_rate",
            }

            # 1 creative user is below floor; 5 software users are the smallest
            # visible row and are withheld as complementary suppression.
            assert body["suppressed_segments"]["template_category"] == 2
            assert body["suppressed_segments"]["template"] == 2
            assert body["suppression"]["complementary_applied"] is True
            assert body["suppression"]["suppressed_cells"] == 2
            category_rows = body["breakdowns"]["template_category"]
            assert [row["key"] for row in category_rows] == ["academic"]
            assert category_rows[0]["users"] == 6
            assert category_rows[0]["academic_cv_creates"] == 6
            assert category_rows[0]["detection_hits"] == 6
            assert category_rows[0]["conversions"] == 6
            assert category_rows[0]["forced_conversions"] is None
            assert category_rows[0]["suppressed_fields"] == ["forced_conversions"]
            template_rows = body["breakdowns"]["template"]
            assert [row["key"] for row in template_rows] == [academic_template]
            assert template_rows[0]["users"] == 6
            assert template_rows[0]["forced_conversions"] is None

            reconciliation = body["reconciliation"]
            assert reconciliation["conversion_events"] == 6
            assert reconciliation["converted_variants"] == 6
            assert reconciliation["matched_events"] == 6
            assert reconciliation["unmatched_events"] == 0
            assert reconciliation["forced_events"] is None
            assert reconciliation["parent_linked_events"] == 6
            assert reconciliation["template_linked_creates"] == 12
            assert reconciliation["manual_creates"] == 0
            assert reconciliation["unattributed_events"] is None
            assert set(reconciliation["suppressed_fields"]) == {
                "forced_events",
                "unattributed_events",
            }

            # Explicit UTC day period including today returns the same counts;
            # a range that ends before the events excludes them.
            explicit = await client.get(
                "/admin/analytics/academic-funnel",
                params={
                    "days": 30,
                    "start_date": (now.date() - timedelta(days=1)).isoformat(),
                    "end_date": now.date().isoformat(),
                    "plan": plan,
                },
                headers=headers,
            )
            assert explicit.status_code == 200, explicit.text
            assert _stage(explicit.json(), "academic_cv_creates")["count"] == 12

            excluded = await client.get(
                "/admin/analytics/academic-funnel",
                params={
                    "days": 30,
                    "start_date": (now.date() - timedelta(days=3)).isoformat(),
                    "end_date": (now.date() - timedelta(days=2)).isoformat(),
                    "plan": plan,
                },
                headers=headers,
            )
            assert excluded.status_code == 200, excluded.text
            excluded_body = excluded.json()
            # old academic CV was 60 days ago, so this 2-day window has none.
            assert excluded_body["suppressed"] is False
            assert excluded_body["audience_users"] == 5
            assert _stage(excluded_body, "academic_cv_creates")["count"] == 0
            assert _stage(excluded_body, "conversions")["count"] == 0

            invalid_range = await client.get(
                "/admin/analytics/academic-funnel",
                params={
                    "start_date": now.date().isoformat(),
                    "end_date": (now.date() - timedelta(days=1)).isoformat(),
                },
                headers=headers,
            )
            assert invalid_range.status_code == 422
            long_range = await client.get(
                "/admin/analytics/academic-funnel",
                params={
                    "start_date": (now.date() - timedelta(days=400)).isoformat(),
                    "end_date": now.date().isoformat(),
                },
                headers=headers,
            )
            assert long_range.status_code == 422
        finally:
            await _cleanup(db_session, user_ids=user_ids, template_ids=template_ids)

    async def test_small_audience_is_suppressed_and_empty_audience_is_zero(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        plan = f"acad_small_{uuid.uuid4().hex[:6]}"
        now = datetime.now(timezone.utc)
        user_ids: list[str] = []
        try:
            small_ids = [await _create_user(db_session, plan=plan, created_at=now) for _ in range(4)]
            user_ids = small_ids
            resume_id = await _create_resume(db_session, user_id=small_ids[0], created_at=now)
            await _seed_event(
                db_session,
                small_ids[0],
                action="academic_cv_detected",
                metadata={"resume_id": resume_id},
                created_at=now,
            )
            await _seed_event(
                db_session,
                small_ids[0],
                action="orcid_import_failed",
                metadata={"surface": "publications", "reason": "not_found"},
                created_at=now,
            )

            headers = await _admin_headers(db_session)
            response = await client.get(
                f"/admin/analytics/academic-funnel?days=30&plan={plan}",
                headers=headers,
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["audience_users"] == 4
            assert body["suppressed"] is True
            assert body["suppression"]["audience_suppressed"] is True
            assert body["suppression"]["suppressed_segments"] == {
                "template_category": 0,
                "template": 0,
            }
            assert body["suppression"]["suppressed_cells"] == 0
            assert body["suppressed_cells"] == 0
            assert all(stage["count"] is None for stage in body["funnel"])
            assert all(stage["users"] is None for stage in body["funnel"])
            assert body["orcid"]["imports"] is None
            assert body["orcid"]["failed_fetches"] is None
            assert body["post_conversion"]["converted_variants"] is None
            assert body["breakdowns"] == {"template_category": [], "template": []}
            assert body["reconciliation"]["suppressed"] is True
            assert small_ids[0] not in response.text

            empty_plan = f"acad_empty_{uuid.uuid4().hex[:6]}"
            empty = await client.get(
                f"/admin/analytics/academic-funnel?days=30&plan={empty_plan}",
                headers=headers,
            )
            assert empty.status_code == 200, empty.text
            empty_body = empty.json()
            assert empty_body["audience_users"] == 0
            assert empty_body["suppressed"] is False
            assert _stage(empty_body, "academic_cv_creates")["count"] == 0
            assert _stage(empty_body, "conversions")["count"] == 0
            assert empty_body["orcid"]["failed_fetches"] == 0
            assert empty_body["breakdowns"] == {"template_category": [], "template": []}
            assert empty_body["reconciliation"]["suppressed"] is False
        finally:
            await _cleanup(db_session, user_ids=user_ids, template_ids=[])

    async def test_forced_conversion_endpoint_reports_as_conversion(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch,
    ):
        plan = f"acad_forced_{uuid.uuid4().hex[:6]}"
        now = datetime.now(timezone.utc)
        user_ids: list[str] = []
        try:
            users = [await _create_user(db_session, plan=plan, created_at=now) for _ in range(5)]
            user_ids = users
            headers = await _session_headers(db_session, users[0])
            ticket = SimpleNamespace(refund_payload=lambda: {"job_id": "test"})
            monkeypatch.setattr(
                "app.services.entitlement_service.entitlement_service.has_feature",
                AsyncMock(return_value=True),
            )
            monkeypatch.setattr(
                "app.services.entitlement_service.entitlement_service.enforce_quota",
                AsyncMock(return_value=ticket),
            )
            create_response = await client.post(
                "/resumes/",
                headers=headers,
                json={
                    "title": SECRET_RESUME_TITLE,
                    "latex_content": SECRET_RESUME_LATEX,
                    "document_type": "resume",
                },
            )
            assert create_response.status_code == 201, create_response.text
            parent_id = create_response.json()["id"]
            with (
                patch(
                    "app.api.job_routes._write_initial_redis_state",
                    new_callable=AsyncMock,
                ),
                patch("app.workers.orchestrator.submit_optimize_and_compile"),
            ):
                response = await client.post(
                    f"/resumes/{parent_id}/academic-cv-convert",
                    headers=headers,
                    json={"target_industry": "tech", "force": True},
                )
            assert response.status_code == 201, response.text
            variant_id = response.json()["variant_resume_id"]

            event_row = (
                await db_session.execute(
                    select(UsageAnalytics).where(
                        UsageAnalytics.user_id == users[0],
                        UsageAnalytics.action == "academic_cv_converted",
                    )
                )
            ).scalar_one()
            metadata = event_row.event_metadata or {}
            assert metadata["forced"] is True
            assert metadata["parent_resume_id"] == parent_id
            assert metadata["variant_resume_id"] == variant_id
            assert SECRET_RESUME_TITLE not in json.dumps(metadata)
            assert SECRET_RESUME_LATEX not in json.dumps(metadata)
            assert "latex_content" not in metadata

            headers_admin = await _admin_headers(db_session)
            report_response = await client.get(
                f"/admin/analytics/academic-funnel?days=30&plan={plan}",
                headers=headers_admin,
            )
            assert report_response.status_code == 200, report_response.text
            body = report_response.json()
            assert body["audience_users"] == 5
            assert body["suppressed"] is False
            conversions = _stage(body, "conversions")
            assert conversions["count"] is None
            assert conversions["users"] is None
            assert conversions["forced_count"] is None
            assert conversions["forced_users"] is None
            assert conversions["suppressed"] is True
            assert conversions["forced_suppressed"] is True
            assert body["post_conversion"]["converted_variants"] is None
            assert body["post_conversion"]["suppressed"] is True
            assert body["reconciliation"]["matched_events"] is None
            assert body["reconciliation"]["forced_events"] is None
            assert SECRET_RESUME_TITLE not in report_response.text
            assert SECRET_RESUME_LATEX not in report_response.text
            assert parent_id not in report_response.text
            assert variant_id not in report_response.text
            assert users[0] not in report_response.text
        finally:
            await _cleanup(db_session, user_ids=user_ids, template_ids=[])

    async def test_orcid_instrumentation_success_and_failure_has_no_content(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch,
    ):
        plan = f"acad_orcid_{uuid.uuid4().hex[:6]}"
        now = datetime.now(timezone.utc)
        user_ids: list[str] = []
        orcid_id = "0000-0002-1825-0097"
        try:
            users = [await _create_user(db_session, plan=plan, created_at=now) for _ in range(5)]
            user_ids = users
            headers = await _session_headers(db_session, users[0])
            monkeypatch.setattr(
                "app.services.entitlement_service.entitlement_service.has_feature",
                AsyncMock(return_value=True),
            )

            # Successful publications-panel fetch with secret publication data.
            secret_pub = Publication(
                title=SECRET_PUBLICATION_TITLE,
                authors=[SECRET_PUBLICATION_AUTHOR],
                venue="SECRET_VENUE",
                year=2025,
                doi="10.1234/secret-doi",
                url="https://example.test/secret",
                pub_type="journal",
            )
            with (
                patch(
                    "app.api.ai_routes.publications_service.fetch_from_orcid",
                    new=AsyncMock(return_value=[secret_pub]),
                ),
                patch("app.api.ai_routes.cache_manager.get", new=AsyncMock(return_value=None)),
                patch("app.api.ai_routes.cache_manager.set", new=AsyncMock()),
            ):
                ok = await client.post(
                    "/ai/generate-publications",
                    headers=headers,
                    json={"identifier": orcid_id},
                )
            assert ok.status_code == 200, ok.text

            success_event = (
                await db_session.execute(
                    select(UsageAnalytics).where(
                        UsageAnalytics.user_id == users[0],
                        UsageAnalytics.action == "orcid_import_succeeded",
                    )
                )
            ).scalar_one()
            success_metadata = success_event.event_metadata or {}
            assert success_metadata["surface"] == "publications"
            assert success_metadata["publication_count"] == 1
            serialized_success = json.dumps(success_metadata)
            assert orcid_id not in serialized_success
            assert SECRET_PUBLICATION_TITLE not in serialized_success
            assert SECRET_PUBLICATION_AUTHOR not in serialized_success
            assert "title" not in success_metadata
            assert "authors" not in success_metadata

            # Failed ORCID fetch through the AI publications panel.
            with (
                patch(
                    "app.api.ai_routes.publications_service.fetch_from_orcid",
                    new=AsyncMock(side_effect=OrcidNotFoundError("ORCID iD not found")),
                ),
                patch("app.api.ai_routes.cache_manager.get", new=AsyncMock(return_value=None)),
            ):
                failed = await client.post(
                    "/ai/generate-publications",
                    headers=headers,
                    json={"identifier": orcid_id},
                )
            assert failed.status_code == 422, failed.text

            # Failed ORCID fetch through the reference manager.
            with (
                patch(
                    "app.api.reference_routes._enforce_reference_budget",
                    new=AsyncMock(),
                ),
                patch(
                    "app.api.reference_routes.reference_service.fetch_orcid_works",
                    new=AsyncMock(side_effect=ValueError(f"ORCID profile not found: {orcid_id}")),
                ),
            ):
                failed_ref = await client.post(
                    "/references/fetch-orcid",
                    headers=headers,
                    json={"orcid_id": orcid_id},
                )
            assert failed_ref.status_code == 404, failed_ref.text

            failed_rows = (
                (
                    await db_session.execute(
                        select(UsageAnalytics).where(
                            UsageAnalytics.user_id == users[0],
                            UsageAnalytics.action == "orcid_import_failed",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(failed_rows) == 2
            surfaces = {(row.event_metadata or {}).get("surface") for row in failed_rows}
            assert surfaces == {"publications", "references"}
            for row in failed_rows:
                metadata = row.event_metadata or {}
                assert metadata.get("reason") == "not_found"
                serialized = json.dumps(metadata)
                assert orcid_id not in serialized
                assert SECRET_PUBLICATION_TITLE not in serialized
                assert SECRET_PUBLICATION_AUTHOR not in serialized
                assert "orcid" not in metadata

            # Reference budget rejection is recorded as a failed ORCID fetch.
            with patch(
                "app.api.reference_routes._enforce_reference_budget",
                new=AsyncMock(
                    side_effect=HTTPException(status_code=429, detail="budget")
                ),
            ):
                budget_failed = await client.post(
                    "/references/fetch-orcid",
                    headers=headers,
                    json={"orcid_id": orcid_id},
                )
            assert budget_failed.status_code == 429, budget_failed.text
            budget_row = (
                await db_session.execute(
                    select(UsageAnalytics).where(
                        UsageAnalytics.user_id == users[0],
                        UsageAnalytics.action == "orcid_import_failed",
                    )
                )
            ).scalars().all()
            assert any(
                (row.event_metadata or {}).get("reason") == "budget"
                and (row.event_metadata or {}).get("surface") == "references"
                for row in budget_row
            )

            headers_admin = await _admin_headers(db_session)
            report_response = await client.get(
                f"/admin/analytics/academic-funnel?days=30&plan={plan}",
                headers=headers_admin,
            )
            assert report_response.status_code == 200, report_response.text
            body = report_response.json()
            assert body["orcid"]["imports"] is None
            assert body["orcid"]["failed_fetches"] is None
            assert body["orcid"]["failed_fetch_users"] is None
            assert body["orcid"]["failure_rate"] is None
            assert body["orcid"]["suppressed"] is True
            assert _stage(body, "orcid_imports")["count"] is None
            assert _stage(body, "orcid_imports")["suppressed"] is True
            for secret in (
                orcid_id,
                SECRET_PUBLICATION_TITLE,
                SECRET_PUBLICATION_AUTHOR,
                "SECRET_VENUE",
                "10.1234/secret-doi",
            ):
                assert secret not in report_response.text
        finally:
            await _cleanup(db_session, user_ids=user_ids, template_ids=[])

    async def test_report_detection_hit_instrumentation_has_no_content(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch,
    ):
        plan = f"acad_detect_{uuid.uuid4().hex[:6]}"
        now = datetime.now(timezone.utc)
        user_ids: list[str] = []
        try:
            user_id = await _create_user(db_session, plan=plan, created_at=now)
            user_ids.append(user_id)
            headers = await _session_headers(db_session, user_id)
            monkeypatch.setattr(
                "app.services.entitlement_service.entitlement_service.has_feature",
                AsyncMock(return_value=True),
            )
            create_response = await client.post(
                "/resumes/",
                headers=headers,
                json={
                    "title": SECRET_RESUME_TITLE,
                    "latex_content": (
                        "\\documentclass{article}\\begin{document}"
                        + SECRET_RESUME_LATEX
                        + "\\section{Publications}Paper.\\section{Research}Lab."
                        + "\\end{document}"
                    ),
                    "document_type": "academic_cv",
                },
            )
            assert create_response.status_code == 201, create_response.text
            resume_id = create_response.json()["id"]
            report = await client.get(f"/resumes/{resume_id}/academic-cv-report", headers=headers)
            assert report.status_code == 200, report.text
            assert report.json()["is_academic_cv"] is True

            rows = (
                (
                    await db_session.execute(
                        select(UsageAnalytics).where(
                            UsageAnalytics.user_id == user_id,
                            UsageAnalytics.action == "academic_cv_detected",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(rows) == 1
            metadata = rows[0].event_metadata or {}
            assert metadata["resume_id"] == resume_id
            assert metadata["detected_section_count"] >= 2
            assert set(metadata) == {
                "resume_id",
                "document_type",
                "detected_section_count",
            }
            serialized = json.dumps(metadata)
            assert SECRET_RESUME_TITLE not in serialized
            assert SECRET_RESUME_LATEX not in serialized
            assert "detected_sections" not in metadata
        finally:
            await _cleanup(db_session, user_ids=user_ids, template_ids=[])

    async def test_publication_insert_client_event_is_allowlisted_and_aggregate(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        plan = f"acad_insert_{uuid.uuid4().hex[:6]}"
        now = datetime.now(timezone.utc)
        user_ids: list[str] = []
        try:
            user_id = await _create_user(db_session, plan=plan, created_at=now)
            user_ids.append(user_id)
            headers = await _session_headers(db_session, user_id)
            response = await client.post(
                "/analytics/track",
                headers=headers,
                json={
                    "event_type": "publication_inserted",
                    "metadata": {"surface": "publications", "publication_count": 2},
                },
            )
            assert response.status_code == 201, response.text
            row = (
                await db_session.execute(
                    select(UsageAnalytics).where(
                        UsageAnalytics.user_id == user_id,
                        UsageAnalytics.action == "publication_inserted",
                    )
                )
            ).scalar_one()
            assert row.event_metadata == {
                "surface": "publications",
                "publication_count": 2,
            }
        finally:
            await _cleanup(db_session, user_ids=user_ids, template_ids=[])

    async def test_suppressed_template_withholds_category_and_complements_siblings(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        plan = f"acad_hier_{uuid.uuid4().hex[:6]}"
        now = datetime.now(timezone.utc)
        user_ids: list[str] = []
        template_ids: list[str] = []
        try:
            academic_big = await _create_template(
                db_session, category="academic", name="Hierarchy Academic Big"
            )
            academic_small = await _create_template(
                db_session, category="academic", name="Hierarchy Academic Small"
            )
            software_template = await _create_template(
                db_session, category="software_engineering", name="Hierarchy Software"
            )
            template_ids = [academic_big, academic_small, software_template]
            users = [
                await _create_user(db_session, plan=plan, created_at=now)
                for _ in range(15)
            ]
            user_ids = users
            for index, user_id in enumerate(users):
                if index < 8:
                    template_id = academic_big
                elif index == 8:
                    template_id = academic_small
                else:
                    template_id = software_template
                await _create_resume(
                    db_session,
                    user_id=user_id,
                    document_type="academic_cv",
                    selected_template_id=template_id,
                    created_at=now,
                )

            headers = await _admin_headers(db_session)
            response = await client.get(
                f"/admin/analytics/academic-funnel?days=30&plan={plan}",
                headers=headers,
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["audience_users"] == 15
            assert body["breakdowns"]["template_category"] == []
            assert body["breakdowns"]["template"] == []
            assert body["suppressed_segments"]["template_category"] == 2
            assert body["suppressed_segments"]["template"] == 3
            assert body["suppression"]["complementary_applied"] is True
            serialized = response.text
            for label in (
                "Hierarchy Academic Big",
                "Hierarchy Academic Small",
                "Hierarchy Software",
            ):
                assert label not in serialized
        finally:
            await _cleanup(db_session, user_ids=user_ids, template_ids=template_ids)

    async def test_endpoint_is_admin_only(self, client: AsyncClient, db_session: AsyncSession):
        plan = f"acad_access_{uuid.uuid4().hex[:6]}"
        user_id = await _create_user(db_session, plan=plan)
        headers = await _session_headers(db_session, user_id)
        try:
            assert (await client.get("/admin/analytics/academic-funnel?days=7")).status_code == 401
            assert (await client.get("/admin/analytics/academic-funnel?days=7", headers=headers)).status_code == 403
            admin = await _admin_headers(db_session)
            allowed = await client.get("/admin/analytics/academic-funnel?days=7", headers=admin)
            assert allowed.status_code == 200
            assert allowed.json()["privacy"]["aggregate_only"] is True
        finally:
            await _cleanup(db_session, user_ids=[user_id], template_ids=[])

    async def test_no_new_migration_added_for_funnel(self):
        versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
        added = [path.name for path in versions.glob("*.py") if "2147" in path.name or "academic_funnel" in path.name]
        assert added == []
