"""Regression coverage for analytics operations (issue #2317).

Covers the prioritized acceptance items:

* server-side compile event emission with one event per compilation row;
* template/plan attribution on the admitted compilation and its event;
* the Modal trigger + stale-rollup alert for ``admin_daily_metrics``;
* one UTC calendar-day definition for every ``days=N`` dashboard;
* the admin plan-catalog cache.
"""

from __future__ import annotations

import ast
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import job_routes, plan_catalog_routes
from app.services import admin_alert_service
from app.services.admin_daily_metrics_service import (
    daily_series,
    refresh_daily_metrics,
)
from app.services.analytics_definitions import (
    previous_utc_day_window,
    utc_day_window,
)
from app.services.analytics_service import analytics_service

PREFIX = "test_2317"
BACKEND = Path(__file__).resolve().parents[1]
MODAL_APP = BACKEND / "modal_app.py"


def _email() -> str:
    return f"{PREFIX}_{uuid.uuid4().hex}@example.com"


async def _user(db: AsyncSession) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, created_at, is_test_account) "
            "VALUES (:id, :email, 'Analytics Operations User', 'user', true, "
            "'free', 'active', false, :created, false)"
        ),
        {"id": user_id, "email": _email(), "created": datetime.now(timezone.utc)},
    )
    await db.commit()
    return user_id


async def _resume(db: AsyncSession, user_id: str, template_id: str) -> str:
    resume_id = str(uuid.uuid4())
    latex = "\\documentclass{article}\\begin{document}analytics\\end{document}"
    await db.execute(
        text(
            "INSERT INTO resume_templates (id, name, category, latex_content, is_active) "
            "VALUES (:id, :name, 'technical', 'template', true)"
        ),
        {"id": template_id, "name": f"{PREFIX}_template_{template_id[:8]}"},
    )
    await db.execute(
        text(
            "INSERT INTO resumes (id, user_id, title, latex_content, selected_template_id, "
            "created_at, updated_at) VALUES "
            "(:id, :uid, 'Analytics operations', :latex, :template, now(), now())"
        ),
        {
            "id": resume_id,
            "uid": user_id,
            "latex": latex,
            "template": template_id,
        },
    )
    await db.commit()
    return resume_id


async def _cleanup(db: AsyncSession, user_ids: list[str]) -> None:
    if not user_ids:
        return
    ids = {"ids": user_ids}
    for table in (
        "usage_analytics",
        "compilations",
        "job_finalizations",
        "optimizations",
        "resumes",
    ):
        await db.execute(
            text(f"DELETE FROM {table} WHERE user_id = ANY(CAST(:ids AS uuid[]))"),
            ids,
        )
    await db.execute(
        text("DELETE FROM users WHERE id = ANY(CAST(:ids AS uuid[]))"), ids
    )
    await db.execute(
        text("DELETE FROM resume_templates WHERE name LIKE :prefix"),
        {"prefix": f"{PREFIX}%"},
    )
    await db.commit()


class TestCompileEventEmission:
    async def test_admission_writes_one_event_with_template_and_terminal_update_reuses_it(
        self, db_session: AsyncSession, monkeypatch
    ):
        user_id = await _user(db_session)
        template_id = str(uuid.uuid4())
        resume_id = await _resume(db_session, user_id, template_id)
        latex = "\\documentclass{article}\\begin{document}analytics\\end{document}"

        monkeypatch.setattr(
            job_routes, "_resolve_user_plan", AsyncMock(return_value="pro")
        )
        monkeypatch.setattr(
            job_routes, "_consume_job_quota", AsyncMock(return_value=None)
        )
        monkeypatch.setattr(job_routes, "submit_async", AsyncMock())
        for name in (
            "_write_initial_redis_state",
            "_mark_dispatch_started",
            "_mark_dispatch_accepted",
        ):
            monkeypatch.setattr(job_routes, name, AsyncMock(return_value=True))
        monkeypatch.setattr(
            job_routes.entitlement_service, "has_feature", AsyncMock(return_value=True)
        )
        monkeypatch.setattr(
            job_routes.entitlement_service,
            "has_feature_for_plan",
            AsyncMock(return_value=True),
        )

        try:
            response = await job_routes.submit_job(
                job_routes.JobSubmissionRequest(
                    job_type="latex_compilation",
                    latex_content=latex,
                    metadata={"resume_id": resume_id},
                    compiler="pdflatex",
                ),
                SimpleNamespace(client=SimpleNamespace(host="127.0.0.1")),
                db_session,
                user_id,
            )
            await job_routes.drain_background_dispatches()
            assert response.success

            row = (
                await db_session.execute(
                    text(
                        "SELECT template_id, plan_family FROM compilations "
                        "WHERE job_id = :job"
                    ),
                    {"job": response.job_id},
                )
            ).one()
            assert str(row.template_id) == template_id
            assert row.plan_family == "pro"

            events = (
                await db_session.execute(
                    text(
                        "SELECT event_metadata FROM usage_analytics "
                        "WHERE action = 'compile' "
                        "AND event_metadata->>'compilation_id' = :job"
                    ),
                    {"job": response.job_id},
                )
            ).all()
            assert len(events) == 1
            event = events[0].event_metadata
            assert event["event_id"] == f"compile:{response.job_id}"
            assert event["template_id"] == template_id
            assert event["plan"] == "pro"
            assert event["status"] == "processing"

            # The worker/client terminal callback must update, never duplicate.
            assert await analytics_service.track_compilation_event(
                db=db_session,
                user_id=user_id,
                device_fingerprint=None,
                compilation_id=response.job_id,
                status="completed",
                compilation_time=1.5,
            )
            updated = (
                await db_session.execute(
                    text(
                        "SELECT event_metadata FROM usage_analytics "
                        "WHERE action = 'compile' "
                        "AND event_metadata->>'compilation_id' = :job"
                    ),
                    {"job": response.job_id},
                )
            ).all()
            assert len(updated) == 1
            assert updated[0].event_metadata["status"] == "completed"
            assert updated[0].event_metadata["compilation_time"] == 1.5

            count = (
                await db_session.execute(
                    text(
                        "SELECT count(*) FROM compilations WHERE job_id = :job"
                    ),
                    {"job": response.job_id},
                )
            ).scalar_one()
            assert count == 1
        finally:
            await _cleanup(db_session, [user_id])

    async def test_public_compile_admission_emits_one_event(
        self, db_session: AsyncSession, monkeypatch
    ):
        user_id = await _user(db_session)
        job_id = f"{PREFIX}_public_{uuid.uuid4().hex}"
        await db_session.execute(
            text(
                "INSERT INTO compilations (id, user_id, job_id, status, plan_family) "
                "VALUES (:id, :uid, :job, 'processing', 'pro')"
            ),
            {"id": str(uuid.uuid4()), "uid": user_id, "job": job_id},
        )
        await db_session.commit()
        try:
            assert await analytics_service.track_compilation_event(
                db=db_session,
                user_id=user_id,
                device_fingerprint=None,
                compilation_id=job_id,
                status="processing",
            )
            assert await analytics_service.track_compilation_event(
                db=db_session,
                user_id=user_id,
                device_fingerprint="device-1",
                compilation_id=job_id,
                status="failed",
            )
            rows = (
                await db_session.execute(
                    text(
                        "SELECT event_metadata FROM usage_analytics "
                        "WHERE action = 'compile' "
                        "AND event_metadata->>'compilation_id' = :job"
                    ),
                    {"job": job_id},
                )
            ).all()
            assert len(rows) == 1
            assert rows[0].event_metadata["status"] == "failed"
            assert rows[0].event_metadata["plan"] == "pro"
        finally:
            await _cleanup(db_session, [user_id])


class TestDailyMetricsOperations:
    def test_modal_runner_spawns_the_rollup_refresh(self):
        tree = ast.parse(MODAL_APP.read_text(encoding="utf-8"))
        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        runner = functions["run_scheduled_daily_metrics_refresh"]
        assert any(
            isinstance(node, ast.ImportFrom)
            and node.module == "app.workers.cleanup_worker"
            and any(alias.name == "refresh_daily_metrics_task" for alias in node.names)
            for node in ast.walk(runner)
        )
        fanout = functions["scheduled_five_minute_maintenance"]
        assert any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "spawn"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "run_scheduled_daily_metrics_refresh"
            for node in ast.walk(fanout)
        )

    async def test_stale_or_missing_rollup_opens_an_alert_and_fresh_clears_it(
        self, db_session: AsyncSession
    ):
        await db_session.execute(text("DELETE FROM admin_daily_metrics"))
        await db_session.execute(
            text("DELETE FROM admin_alerts WHERE dedupe_key = 'analytics.rollup_stale'")
        )
        await db_session.commit()
        now = datetime.now(timezone.utc)

        missing = await admin_alert_service.collect_signals(db_session, now)
        signal = next(
            (item for item in missing if item["dedupe_key"] == "analytics.rollup_stale"),
            None,
        )
        assert signal is not None
        assert signal["payload"]["reason"] == "no_rollup"
        assert signal["payload"]["rollup_rows"] == 0

        # A fresh snapshot must clear the condition on the next evaluation.
        await refresh_daily_metrics(db_session, days=2, now=now)
        fresh = await admin_alert_service.collect_signals(db_session, now)
        assert all(
            item["dedupe_key"] != "analytics.rollup_stale" for item in fresh
        )

    async def test_auto_save_checkpoints_are_not_optimizations(
        self, db_session: AsyncSession
    ):
        user_id = await _user(db_session)
        resume_id = str(uuid.uuid4())
        await db_session.execute(
            text(
                "INSERT INTO resumes (id, user_id, title, latex_content, created_at, updated_at) "
                "VALUES (:id, :uid, 'Rollup ownership', 'x', now(), now())"
            ),
            {"id": resume_id, "uid": user_id},
        )
        now = datetime.now(timezone.utc)
        try:
            # The rollup is global. Measure the delta from the current snapshot
            # so another test's optimization in today's shared window cannot
            # change the expected count.
            await refresh_daily_metrics(db_session, days=2, now=now)
            baseline = (
                await db_session.execute(
                    text(
                        "SELECT optimizations FROM admin_daily_metrics "
                        "WHERE metric_date = :day"
                    ),
                    {"day": now.date()},
                )
            ).scalar_one_or_none() or 0

            for auto_save in (False, True):
                await db_session.execute(
                    text(
                        "INSERT INTO optimizations (id, user_id, resume_id, job_description, "
                        "original_latex, optimized_latex, provider, model, created_at, "
                        "is_auto_save, is_checkpoint) VALUES "
                        "(:id, :uid, :rid, 'jd', 'a', 'b', 'openai', 'gpt-4o-mini', now(), "
                        ":auto, :auto)"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "uid": user_id,
                        "rid": resume_id,
                        "auto": auto_save,
                    },
                )
            await db_session.commit()

            result = await refresh_daily_metrics(db_session, days=2, now=now)
            assert result["status"] == "refreshed"
            today = (
                await db_session.execute(
                    text(
                        "SELECT optimizations FROM admin_daily_metrics "
                        "WHERE metric_date = :day"
                    ),
                    {"day": now.date()},
                )
            ).scalar_one()
            assert today == baseline + 1
        finally:
            await _cleanup(db_session, [user_id])
            # Remove the test's contribution from the shared rollup.
            await refresh_daily_metrics(db_session, days=2, now=now)


class TestSharedUtcDayWindow:
    def test_window_is_inclusive_utc_calendar_days(self):
        now = datetime(2026, 12, 1, 23, 30, tzinfo=timezone.utc)
        start_day, end_day, start_at, end_at, days = utc_day_window(30, now=now)
        assert days == 30
        assert end_day == now.date()
        assert start_day == now.date() - timedelta(days=29)
        assert start_at == datetime(2026, 11, 2, tzinfo=timezone.utc)
        assert end_at == datetime(2026, 12, 2, tzinfo=timezone.utc)

    def test_previous_window_is_the_same_length_and_touches_current(self):
        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        _, _, start_at, end_at, days = utc_day_window(7, now=now)
        _, _, previous_start, previous_end, previous_days = previous_utc_day_window(
            7, now=now
        )
        assert previous_days == days
        assert previous_end == start_at
        assert previous_end - previous_start == end_at - start_at

    async def test_overview_sections_share_the_same_utc_interval(
        self, db_session: AsyncSession
    ):
        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        system = await analytics_service.get_system_analytics(
            db_session, days=30, now=now
        )
        funnel = await analytics_service.get_conversion_funnel(
            db_session, days=30, now=now
        )
        series, descriptor = await daily_series(db_session, days=30, now=now)
        assert system["window"]["start_date"] == "2026-11-02"
        assert system["window"]["end_date"] == "2026-12-01"
        assert funnel["window"] == system["window"]
        assert series[0]["date"] == system["window"]["start_date"]
        assert series[-1]["date"] == system["window"]["end_date"]
        assert descriptor["source"] in {"rollup", "base_tables"}


class TestPlanCatalogCache:
    async def test_repeated_admin_reads_use_the_cached_constant_catalog(
        self, monkeypatch
    ):
        plan_catalog_routes.reset_plan_catalog_cache()
        payload = {
            "plans": {"pro": {"name": "Professional"}},
            "editable_fields": [],
            "pricing_policy": "policy",
            "quota_policy": "policy",
        }
        list_plans = AsyncMock(return_value=payload["plans"])
        monkeypatch.setattr(plan_catalog_routes.plan_catalog_service, "list_plans", list_plans)
        monkeypatch.setattr(
            plan_catalog_routes.feature_flag_service,
            "get_flag",
            AsyncMock(return_value=True),
        )
        try:
            first = await plan_catalog_routes.get_plan_catalog(
                db=SimpleNamespace(), _="admin-2317"
            )
            second = await plan_catalog_routes.get_plan_catalog(
                db=SimpleNamespace(), _="admin-2317"
            )
            assert first == second
            assert list_plans.await_count == 1
            plan_catalog_routes.reset_plan_catalog_cache()
            await plan_catalog_routes.get_plan_catalog(
                db=SimpleNamespace(), _="admin-2317"
            )
            assert list_plans.await_count == 2
        finally:
            plan_catalog_routes.reset_plan_catalog_cache()
