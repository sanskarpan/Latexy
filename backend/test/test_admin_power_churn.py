"""Power vs churned cohort comparison (#2086, ``power_churn_v1``).

Covers qualification weeks/features, churn precedence, paid-cancellation
exclusions, account-age inactivity guard, metric-window stability, suppression,
plan-cell suppression, Wilson/Newcombe intervals, support signals privacy and
admin-only access.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.admin_power_churn_service import (
    admin_power_churn_service,
    newcombe_difference_interval,
    wilson_interval,
)

SECRET_NOTE = "PRIVATE NOTE BODY DO NOT LEAK PC 2086"
SECRET_REASON = "PRIVATE REFUND REASON pc-2086@example.test"
DOCS_PATH = Path(__file__).resolve().parents[2] / "docs" / "admin" / "power-churn-cohorts.md"


def test_docs_define_power_churn_v1_and_windows():
    doc = DOCS_PATH.read_text(encoding="utf-8")
    for phrase in (
        "power_churn_v1",
        "84-day",
        "90 days",
        "30-day",
        "5 distinct UTC ISO",
        "3 distinct",
        "expired",
        "refunded",
        "cancel_scheduled",
        "Wilson",
        "Newcombe",
        "descriptive only",
        "causal",
    ):
        assert phrase in doc


def test_wilson_and_newcombe_intervals_are_bounded_and_available():
    interval = wilson_interval(5, 10)
    assert interval is not None
    lower, upper = interval
    assert 0.0 <= lower < 0.5 < upper <= 1.0
    assert wilson_interval(0, 0) is None
    diff = newcombe_difference_interval(4, 5, 1, 5)
    assert diff is not None
    assert -1.0 <= diff[0] < diff[1] <= 1.0
    assert diff[1] > 0
    assert newcombe_difference_interval(4, 4, 1, 4) is not None
    assert newcombe_difference_interval(4, 0, 1, 5) is None


async def _create_user(
    db: AsyncSession,
    *,
    plan: str,
    role: str = "user",
    created_at: datetime,
    is_test_account: bool = False,
) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, is_test_account, created_at) "
            "VALUES (:id, :email, 'Power Churn User', :role, true, :plan, "
            "'active', false, :test, :created)"
        ),
        {
            "id": user_id,
            "email": f"test_pc_{user_id.replace('-', '')}@example.com",
            "role": role,
            "plan": plan,
            "test": is_test_account,
            "created": created_at,
        },
    )
    await db.commit()
    return user_id


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_pc_{uuid.uuid4().hex}"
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


async def _seed_event(
    db: AsyncSession,
    *,
    user_id: str | None,
    feature: str,
    created_at: datetime,
    action: str = "feature_usage",
) -> None:
    await db.execute(
        text(
            "INSERT INTO usage_analytics (id, user_id, action, resource_type, "
            "event_metadata, created_at) "
            "VALUES (:id, :uid, :action, 'feature', CAST(:metadata AS JSONB), :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "action": action,
            "metadata": json.dumps({"feature": feature}),
            "created": created_at,
        },
    )


async def _seed_cancellation(
    db: AsyncSession,
    *,
    user_id: str,
    plan: str,
    event_type: str,
    status: str,
    previous_status: str | None,
    effective_at: datetime,
    plan_id: str | None = None,
) -> None:
    await db.execute(
        text(
            "INSERT INTO subscription_history (id, user_id, subscription_id, plan_id, "
            "previous_plan_id, status, previous_status, event_type, reason, source, effective_at) "
            "VALUES (:id, :uid, NULL, :plan, NULL, :status, :previous, :event_type, "
            "'customer_request', 'billing', :effective)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "plan": plan_id or plan,
            "status": status,
            "previous": previous_status,
            "event_type": event_type,
            "effective": effective_at,
        },
    )


async def _seed_power_activity(
    db: AsyncSession,
    *,
    user_id: str,
    first_activity: datetime,
) -> None:
    # Five distinct UTC ISO weeks (7 days apart) and three canonical features.
    features = ("compile", "llm_optimize", "exports")
    for index in range(5):
        await _seed_event(
            db,
            user_id=user_id,
            feature=features[index % len(features)],
            created_at=first_activity + timedelta(days=index * 7),
        )


async def _cleanup(db: AsyncSession, user_ids: list[str]) -> None:
    if not user_ids:
        return
    await db.execute(
        text(
            "DELETE FROM admin_refund_requests WHERE payment_id IN "
            "(SELECT id FROM payments WHERE user_id = ANY(CAST(:ids AS uuid[])))"
        ),
        {"ids": user_ids},
    )
    await db.execute(
        text(
            "DELETE FROM admin_user_notes WHERE target_user_id = ANY(CAST(:ids AS uuid[]))"
        ),
        {"ids": user_ids},
    )
    await db.execute(
        text(
            "DELETE FROM admin_user_tags WHERE target_user_id = ANY(CAST(:ids AS uuid[]))"
        ),
        {"ids": user_ids},
    )
    for table in (
        "usage_analytics",
        "optimizations",
        "compilations",
        "resumes",
        "payments",
        "subscriptions",
        "subscription_history",
    ):
        await db.execute(
            text(f"DELETE FROM {table} WHERE user_id = ANY(CAST(:ids AS uuid[]))"),
            {"ids": user_ids},
        )
    await db.execute(
        text("DELETE FROM session WHERE token LIKE 'test_sess_pc_%'")
    )
    await db.execute(
        text("DELETE FROM users WHERE id = ANY(CAST(:ids AS uuid[]))"),
        {"ids": user_ids},
    )
    await db.commit()


async def _seed_support_world(
    db: AsyncSession,
    *,
    plan: str,
    power_ids: list[str],
    now: datetime,
) -> None:
    # Power user 0: admin note + tag.
    await db.execute(
        text(
            "INSERT INTO admin_user_notes (id, target_user_id, author_user_id, author_role, "
            "body, tags, visibility, version, created_at, updated_at) "
            "VALUES (:id, :uid, NULL, 'admin', :body, CAST('[]' AS jsonb), "
            "'internal', 1, :created, :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": power_ids[0],
            "body": SECRET_NOTE,
            "created": now - timedelta(days=1),
        },
    )
    await db.execute(
        text(
            "INSERT INTO admin_user_tags (id, target_user_id, tag, created_by_role, created_at) "
            "VALUES (:id, :uid, 'power-cohort', 'admin', :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": power_ids[0],
            "created": now - timedelta(days=1),
        },
    )
    # Power user 1: payment + goodwill request. Reason must not leak.
    payment_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO payments (id, user_id, subscription_id, provider, provider_payment_id, "
            "amount, currency, status, created_at) "
            "VALUES (:id, :uid, NULL, 'dodo', :provider, 5000, 'INR', 'paid', :created)"
        ),
        {
            "id": payment_id,
            "uid": power_ids[1],
            "provider": f"pc_pay_{uuid.uuid4().hex[:12]}",
            "created": now - timedelta(days=1),
        },
    )
    await db.execute(
        text(
            "INSERT INTO admin_refund_requests (id, payment_id, status, amount, currency, "
            "request_kind, reason, requested_by, requested_at) "
            "VALUES (:id, :payment, 'pending', 500, 'INR', 'goodwill', :reason, "
            "'pc-admin', :requested)"
        ),
        {
            "id": str(uuid.uuid4()),
            "payment": payment_id,
            "reason": SECRET_REASON,
            "requested": now - timedelta(days=1),
        },
    )
    # Power user 2: support audit action. Reason must not leak.
    await db.execute(
        text(
            "INSERT INTO admin_audit_log (id, actor_user_id, actor_email, action, "
            "target_type, target_id, reason, created_at) "
            "VALUES (:id, 'pc-admin', 'admin@example.test', "
            "'user.verification_email.send.completed', 'user', :target, :reason, :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "target": power_ids[2],
            "reason": SECRET_REASON,
            "created": now - timedelta(days=1),
        },
    )
    await db.commit()


class TestPowerChurnCohorts:
    async def test_cohorts_metrics_suppression_reconciliation_and_privacy(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        now = datetime.now(timezone.utc)
        plan = f"pc_world_{uuid.uuid4().hex[:8]}"
        user_ids: list[str] = []
        try:
            power_ids: list[str] = []
            for index in range(5):
                first_activity = now - timedelta(days=70)
                created_at = (
                    first_activity - timedelta(days=2)
                    if index == 0
                    else now - timedelta(days=120)
                )
                user_id = await _create_user(
                    db_session, plan=plan, created_at=created_at
                )
                power_ids.append(user_id)
                user_ids.append(user_id)
                await _seed_power_activity(
                    db_session, user_id=user_id, first_activity=first_activity
                )
            # Recent metric-window events: 3 AI users, 2 export users.
            for index, user_id in enumerate(power_ids):
                await _seed_event(
                    db_session,
                    user_id=user_id,
                    feature="ats_score",
                    created_at=now - timedelta(hours=2),
                )
            for user_id in power_ids[:3]:
                await _seed_event(
                    db_session,
                    user_id=user_id,
                    feature="llm_optimize",
                    created_at=now - timedelta(hours=1),
                )
            for user_id in power_ids[:2]:
                await _seed_event(
                    db_session,
                    user_id=user_id,
                    feature="exports",
                    created_at=now - timedelta(hours=1),
                )

            churned_ids: list[str] = []
            for index in range(5):
                user_id = await _create_user(
                    db_session,
                    plan=plan,
                    created_at=now - timedelta(days=120) if index < 4 else now - timedelta(days=60),
                )
                churned_ids.append(user_id)
                user_ids.append(user_id)
                if index < 4:
                    await _seed_cancellation(
                        db_session,
                        user_id=user_id,
                        plan=plan,
                        event_type="cancelled",
                        status="cancelled",
                        previous_status="active",
                        effective_at=now - timedelta(days=5),
                    )
                    await _seed_event(
                        db_session,
                        user_id=user_id,
                        feature="compile",
                        created_at=now - timedelta(hours=3),
                    )
                # index 4 has no activity and is >30 days old: inactive churned.

            # A churned account that ALSO meets power thresholds: churn precedence.
            churned_power_user = churned_ids[0]
            await _seed_power_activity(
                db_session, user_id=churned_power_user, first_activity=now - timedelta(days=70)
            )

            # Non-paid cancellation-like events and a young account must NOT be churned.
            for event_type, status, previous in (
                ("expired", "expired", "active"),
                ("refunded", "refunded", "active"),
                ("cancellation_scheduled", "cancel_scheduled", "active"),
                ("cancelled", "cancelled", "trialing"),
            ):
                extra = await _create_user(
                    db_session, plan=plan, created_at=now - timedelta(days=10)
                )
                user_ids.append(extra)
                await _seed_event(
                    db_session,
                    user_id=extra,
                    feature="compile",
                    created_at=now - timedelta(hours=4),
                )
                await _seed_cancellation(
                    db_session,
                    user_id=extra,
                    plan=plan,
                    event_type=event_type,
                    status=status,
                    previous_status=previous,
                    effective_at=now - timedelta(days=2),
                )
            young_no_activity = await _create_user(
                db_session, plan=plan, created_at=now - timedelta(days=5)
            )
            user_ids.append(young_no_activity)

            # Internal account excluded by default, included with include_internal.
            internal_power = await _create_user(
                db_session,
                plan=plan,
                created_at=now - timedelta(days=120),
                is_test_account=True,
            )
            user_ids.append(internal_power)
            await _seed_power_activity(
                db_session, user_id=internal_power, first_activity=now - timedelta(days=70)
            )
            await _seed_event(
                db_session,
                user_id=internal_power,
                feature="compile",
                created_at=now - timedelta(hours=1),
            )

            # Anonymous row is excluded.
            await _seed_event(
                db_session,
                user_id=None,
                feature="compile",
                created_at=now - timedelta(hours=1),
            )
            await _seed_support_world(
                db_session, plan=plan, power_ids=power_ids, now=now
            )
            await db_session.commit()

            admin_id = await _create_user(
                db_session,
                plan="pro",
                role="admin",
                created_at=now - timedelta(days=120),
            )
            user_ids.append(admin_id)
            admin_headers = await _session_headers(db_session, admin_id)

            response = await client.get(
                f"/admin/analytics/power-churn?days=30&plan={plan}",
                headers=admin_headers,
            )
            assert response.status_code == 200, response.text
            payload = response.text
            assert SECRET_NOTE not in payload
            assert SECRET_REASON not in payload
            assert "pc-2086@example.test" not in payload
            for user_id in user_ids:
                assert user_id not in payload
            body = response.json()

            assert body["definition_version"] == "power_churn_v1"
            assert body["minimum_cohort_size"] == 5
            assert body["cohorts"]["power"]["visible"] is True
            assert body["cohorts"]["churned"]["visible"] is True
            assert body["cohorts"]["power"]["count"] == 5
            assert body["cohorts"]["churned"]["count"] == 5

            power_metrics = body["cohorts"]["power"]["metrics"]
            churned_metrics = body["cohorts"]["churned"]["metrics"]
            assert power_metrics["feature_breadth"]["mean"] > 0
            assert power_metrics["feature_breadth"]["median"] is not None
            assert power_metrics["feature_depth"]["mean"] > 0
            assert power_metrics["activation"]["activated_users"] == 5
            assert power_metrics["activation"]["within_7d_users"] == 1
            assert power_metrics["activation"]["within_7d_rate_pct"] == 20.0
            assert power_metrics["activation"]["within_7d_ci_95_pct"] is not None
            assert power_metrics["activation"]["median_days_signup_to_first_core_value"] is not None
            assert power_metrics["ai_usage"]["users"] == 3
            assert power_metrics["ai_usage"]["rate_pct"] == 60.0
            assert power_metrics["ai_usage"]["ci_95_pct"] is not None
            assert power_metrics["exports"]["users"] == 2
            assert power_metrics["exports"]["events"] == 2
            assert power_metrics["plan_mix"] == [
                {
                    "plan": plan,
                    "label": plan.replace("_", " ").title(),
                    "count": 5,
                    "share_pct": 100.0,
                    "suppressed": False,
                }
            ]
            support = power_metrics["support_signals"]
            assert support["users_with_any_signal"] == 3
            assert support["admin_notes"] == {"users": 1, "count": 1}
            assert support["admin_tags"] == {"users": 1, "count": 1}
            assert support["refund_goodwill_requests"] == {"users": 1, "count": 1}
            assert support["support_audit_actions"] == {"users": 1, "count": 1}

            assert churned_metrics["ai_usage"]["users"] == 0
            assert churned_metrics["exports"]["users"] == 0

            comparison = body["comparison"]
            assert comparison["available"] is True
            proportion_rows = {
                row["metric"]: row
                for row in comparison["rows"]
                if row["kind"] == "proportion"
            }
            assert proportion_rows["ai_usage_rate_pct"]["difference_pp"] == 60.0
            assert proportion_rows["ai_usage_rate_pct"]["ci_95_pp"] is not None
            assert proportion_rows["ai_usage_rate_pct"]["ci_method"] == "newcombe_95"
            assert proportion_rows["export_rate_pct"]["difference_pp"] == 40.0
            continuous_rows = {
                row["metric"]: row
                for row in comparison["rows"]
                if row["kind"] == "continuous"
            }
            assert continuous_rows["feature_breadth_mean"]["ci_95"] is None
            assert continuous_rows["feature_breadth_mean"]["inference"] == "descriptive_only"

            # Metric window 7/30/90 does not change cohort denominators, but
            # changes breadth/depth because old events leave the window.
            bodies = {}
            for days in (7, 30, 90):
                window_response = await client.get(
                    f"/admin/analytics/power-churn?days={days}&plan={plan}",
                    headers=admin_headers,
                )
                assert window_response.status_code == 200
                bodies[days] = window_response.json()
                assert bodies[days]["cohorts"]["power"]["count"] == 5
                assert bodies[days]["cohorts"]["churned"]["count"] == 5
            assert (
                bodies[90]["cohorts"]["power"]["metrics"]["feature_depth"]["mean"]
                > bodies[7]["cohorts"]["power"]["metrics"]["feature_depth"]["mean"]
            )

            # Internal/test accounts are only included with the explicit flag.
            included = await client.get(
                f"/admin/analytics/power-churn?days=30&plan={plan}&include_internal=true",
                headers=admin_headers,
            )
            assert included.status_code == 200
            assert included.json()["cohorts"]["power"]["count"] == 6

            # A plan with no qualifying cohorts suppresses both cohorts entirely.
            empty = await client.get(
                "/admin/analytics/power-churn?days=30&plan=no_such_pc_plan",
                headers=admin_headers,
            )
            assert empty.status_code == 200
            empty_body = empty.json()
            assert empty_body["cohorts"]["power"]["suppressed"] is True
            assert empty_body["cohorts"]["power"]["count"] is None
            assert empty_body["cohorts"]["power"]["metrics"] is None
            assert empty_body["cohorts"]["churned"]["suppressed"] is True
            assert empty_body["comparison"]["available"] is False
            assert empty_body["comparison"]["rows"] == []

            # Admin-only access.
            non_admin = await _create_user(
                db_session, plan=plan, created_at=now - timedelta(days=10)
            )
            user_ids.append(non_admin)
            denied = await client.get(
                "/admin/analytics/power-churn",
                headers=await _session_headers(db_session, non_admin),
            )
            assert denied.status_code == 403
        finally:
            await _cleanup(db_session, user_ids)

    async def test_plan_cells_below_five_are_suppressed(
        self, db_session: AsyncSession
    ):
        now = datetime.now(timezone.utc)
        plan_a = f"pc_a_{uuid.uuid4().hex[:8]}"
        plan_b = f"pc_b_{uuid.uuid4().hex[:8]}"
        user_ids: list[str] = []
        try:
            for index in range(5):
                plan = plan_a if index < 3 else plan_b
                user_id = await _create_user(
                    db_session, plan=plan, created_at=now - timedelta(days=120)
                )
                user_ids.append(user_id)
                await _seed_power_activity(
                    db_session, user_id=user_id, first_activity=now - timedelta(days=70)
                )
                await _seed_event(
                    db_session,
                    user_id=user_id,
                    feature="compile",
                    created_at=now - timedelta(hours=1),
                )
            await db_session.commit()

            body = await admin_power_churn_service.snapshot(
                db_session,
                days=30,
                plan=f"{plan_a},{plan_b}",
            )
            power = body["cohorts"]["power"]
            assert power["visible"] is True
            assert power["count"] == 5
            metrics = power["metrics"]
            assert metrics["suppressed_plan_cells"] == 2
            assert all(cell["suppressed"] is True for cell in metrics["plan_mix"])
            assert all(cell["count"] is None for cell in metrics["plan_mix"])
            assert all(cell["share_pct"] is None for cell in metrics["plan_mix"])
            # A suppressed cohort still withholds every count and difference.
            assert body["cohorts"]["churned"]["suppressed"] is True
            assert body["comparison"]["available"] is False
        finally:
            await _cleanup(db_session, user_ids)

    async def test_inactivity_uses_latest_qualifying_activity(
        self, db_session: AsyncSession
    ):
        now = datetime.now(timezone.utc)
        plan = f"pc_inactive_{uuid.uuid4().hex[:8]}"
        user_ids: list[str] = []
        try:
            # Five accounts created long ago, each with a recent qualifying
            # activity (resume update), are not inactive-churned.
            for _ in range(5):
                user_id = await _create_user(
                    db_session, plan=plan, created_at=now - timedelta(days=120)
                )
                user_ids.append(user_id)
                await db_session.execute(
                    text(
                        "INSERT INTO resumes (id, user_id, title, latex_content, "
                        "created_at, updated_at) "
                        "VALUES (:id, :uid, 'PC resume', 'x', :created, :updated)"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "uid": user_id,
                        "created": now - timedelta(days=100),
                        "updated": now - timedelta(days=10),
                    },
                )
            await db_session.commit()
            body = await admin_power_churn_service.snapshot(
                db_session, days=30, plan=plan
            )
            assert body["cohorts"]["churned"]["suppressed"] is True
            assert body["cohorts"]["power"]["suppressed"] is True
        finally:
            await _cleanup(db_session, user_ids)
