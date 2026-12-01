"""Source-truth reconciliation tests for the #2301-#2306 analytics group.

Every test seeds its own rows in the shared local test database and removes them
again, so it can run alongside the wider admin-analytics suite. The assertions
are deliberately cross-service: a metric that moved in one dashboard must move
by the same amount in the others that claim to answer the same question.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import routes as api_routes
from app.services import admin_daily_metrics_service
from app.services.admin_revenue_service import monthly_amount, revenue_analytics
from app.services.analytics_service import analytics_service
from app.services.checkout_funnel_service import checkout_funnel_service
from app.services.landing_conversion_service import _overall_summary
from app.services.subscription_history_service import subscription_analytics
from app.services.trial_attribution_service import snapshot as trial_attribution_snapshot

PREFIX = "srctruth"


@pytest.fixture(autouse=True)
async def _force_base_table_reconciliation(db_session):
    """Keep these live-delta assertions off another suite's cached rollup.

    The daily-metrics suite refreshes ``admin_daily_metrics`` for the current
    window. A fresh rollup is authoritative for the admin dashboard, but these
    tests assert that a newly inserted payment/refund immediately moves every
    source-of-truth view, so they must exercise the base-table path.
    """
    await db_session.execute(text("DELETE FROM admin_daily_metrics"))
    await db_session.commit()
    yield



def _email() -> str:
    return f"{PREFIX}_{uuid.uuid4().hex}@customer-domain.com"


async def _user(db: AsyncSession) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, created_at, is_test_account) "
            "VALUES (:id, :email, 'Source Truth User', 'user', true, 'free', 'active', false, :created, false)"
        ),
        {"id": user_id, "email": _email(), "created": datetime.now(timezone.utc)},
    )
    await db.commit()
    return user_id


async def _test_user(db: AsyncSession) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, created_at, is_test_account) "
            "VALUES (:id, :email, 'Source Truth Test User', 'user', true, 'free', 'active', false, :created, true)"
        ),
        {"id": user_id, "email": _email(), "created": datetime.now(timezone.utc)},
    )
    await db.commit()
    return user_id


async def _payment(
    db: AsyncSession,
    *,
    user_id: str,
    amount: int = 59900,
    status: str = "paid",
    created_at: datetime | None = None,
    subscription_id: str | None = None,
) -> str:
    payment_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO payments (id, user_id, subscription_id, provider, provider_payment_id, "
            "amount, currency, status, created_at) "
            "VALUES (:id, :uid, :sub, 'dodo', :provider_payment, :amount, 'INR', :status, :created)"
        ),
        {
            "id": payment_id,
            "uid": user_id,
            "sub": subscription_id,
            "provider_payment": f"pay_{uuid.uuid4().hex[:16]}",
            "amount": amount,
            "status": status,
            "created": created_at or datetime.now(timezone.utc),
        },
    )
    await db.commit()
    return payment_id


async def _subscription(
    db: AsyncSession,
    *,
    user_id: str,
    plan_id: str = "pro",
    status: str = "active",
    amount: int = 59900,
    created_at: datetime | None = None,
    period_end: datetime | None = None,
) -> str:
    subscription_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    await db.execute(
        text(
            "INSERT INTO subscriptions (id, user_id, provider, provider_subscription_id, "
            "plan_id, status, current_period_start, current_period_end, quoted_amount, created_at) "
            "VALUES (:id, :uid, 'dodo', :provider_sub, :plan, :status, :start, :end, :amount, :created)"
        ),
        {
            "id": subscription_id,
            "uid": user_id,
            "provider_sub": f"sub_{uuid.uuid4().hex[:12]}",
            "plan": plan_id,
            "status": status,
            "start": (created_at or now) - timedelta(days=1),
            "end": period_end or (now + timedelta(days=20)),
            "amount": amount,
            "created": created_at or now,
        },
    )
    await db.commit()
    return subscription_id


async def _trial(db: AsyncSession, *, created_at: datetime, user_id: str | None = None) -> str:
    trial_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO device_trials "
            "(id, device_fingerprint, usage_count, blocked, last_used, created_at) "
            "VALUES (:id, :fingerprint, 0, false, :created, :created)"
        ),
        {
            "id": trial_id,
            "fingerprint": f"{PREFIX}_{uuid.uuid4().hex}",
            "created": created_at,
        },
    )
    if user_id is not None:
        await db.execute(
            text(
                "INSERT INTO trial_attributions "
                "(id, trial_id, user_id, consent_granted, trial_started_at, paid_at, created_at, updated_at) "
                "VALUES (:id, :trial_id, :uid, true, :created, :paid_at, :created, :created)"
            ),
            {
                "id": str(uuid.uuid4()),
                "trial_id": trial_id,
                "uid": user_id,
                "created": created_at,
                "paid_at": created_at + timedelta(hours=1),
            },
        )
    await db.commit()
    return trial_id


async def _cleanup(db: AsyncSession, user_ids: list[str]) -> None:
    await db.rollback()
    if not user_ids:
        return
    ids = {"ids": user_ids}
    await db.execute(
        text(
            "DELETE FROM payment_refunds WHERE payment_id IN "
            "(SELECT id FROM payments WHERE user_id = ANY(CAST(:ids AS uuid[])))"
        ),
        ids,
    )
    for table in (
        "payments",
        "subscriptions",
        "compilations",
        "usage_analytics",
    ):
        await db.execute(
            text(f"DELETE FROM {table} WHERE user_id = ANY(CAST(:ids AS uuid[]))"),
            ids,
        )
    await db.execute(
        text(
            "DELETE FROM trial_attributions WHERE user_id = ANY(CAST(:ids AS uuid[])) "
            "OR trial_id IN (SELECT id FROM device_trials WHERE device_fingerprint LIKE :prefix)"
        ),
        {"ids": user_ids, "prefix": f"{PREFIX}%"},
    )
    await db.execute(
        text("DELETE FROM device_trials WHERE device_fingerprint LIKE :prefix"),
        {"prefix": f"{PREFIX}%"},
    )
    await db.execute(
        text("DELETE FROM users WHERE id = ANY(CAST(:ids AS uuid[]))"),
        ids,
    )
    await db.commit()


async def _admin_headers(db: AsyncSession) -> tuple[dict[str, str], str]:
    user_id = await _user(db)
    await db.execute(
        text("UPDATE users SET role = 'admin' WHERE id = :id"),
        {"id": user_id},
    )
    token = f"srctruth_sess_{uuid.uuid4().hex}"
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
    return {"Authorization": f"Bearer {token}"}, user_id


# --------------------------------------------------------------------------- #
# #2301 — direct /compile writes exactly one row and one event                #
# --------------------------------------------------------------------------- #


class TestDirectCompileTruth:
    async def test_direct_compile_writes_one_row_and_one_event(
        self, db_session: AsyncSession
    ):
        user_id = await _user(db_session)
        job_id = f"srctruth_job_{uuid.uuid4().hex}"
        result = SimpleNamespace(
            success=True,
            job_id=job_id,
            message="ok",
            compilation_time=1.25,
            pdf_size=2048,
            log_output=None,
        )
        try:
            with (
                patch("app.api.routes._resolve_user_plan", AsyncMock(return_value="pro")),
                patch(
                    "app.api.routes.entitlement_service.enforce_quota",
                    AsyncMock(return_value=None),
                ),
                patch(
                    "app.api.routes.latex_service.validate_latex_content",
                    return_value=True,
                ),
                patch(
                    "app.api.routes.latex_service.compile_latex",
                    AsyncMock(return_value=result),
                ),
                patch("app.api.routes._record_direct_compile_job_owner", AsyncMock()),
            ):
                returned = await api_routes.compile_latex_endpoint(
                    latex_content="\\documentclass{article}\\begin{document}x\\end{document}",
                    file=None,
                    user_id=user_id,
                    db=db_session,
                )
            assert returned is result

            rows = (
                await db_session.execute(
                    text(
                        "SELECT id, status, plan_family, compiler, compilation_time "
                        "FROM compilations WHERE job_id = :job"
                    ),
                    {"job": job_id},
                )
            ).all()
            assert len(rows) == 1
            assert rows[0].status == "completed"
            assert rows[0].plan_family == "pro"
            assert rows[0].compiler == "pdflatex"
            assert rows[0].compilation_time == pytest.approx(1.25)

            events = (
                await db_session.execute(
                    text(
                        "SELECT event_metadata FROM usage_analytics "
                        "WHERE action = 'compile' AND user_id = :uid "
                        "AND event_metadata->>'compilation_id' = :job"
                    ),
                    {"uid": user_id, "job": job_id},
                )
            ).all()
            assert len(events) == 1
            assert events[0].event_metadata["status"] == "completed"
            # One event per job: admission, worker and client callbacks all use
            # the same id, so a retry cannot inflate the compile count.
            assert events[0].event_metadata["event_id"] == f"compile:{job_id}"

            # Replaying the same terminal result must not duplicate either row.
            await api_routes._record_direct_compile(
                db_session,
                user_id=user_id,
                plan="pro",
                result=result,
            )
            row_count = (
                await db_session.execute(
                    text("SELECT count(*) FROM compilations WHERE job_id = :job"),
                    {"job": job_id},
                )
            ).scalar_one()
            event_count = (
                await db_session.execute(
                    text(
                        "SELECT count(*) FROM usage_analytics "
                        "WHERE action = 'compile' AND event_metadata->>'compilation_id' = :job"
                    ),
                    {"job": job_id},
                )
            ).scalar_one()
            assert row_count == 1
            assert event_count == 1
        finally:
            await _cleanup(db_session, [user_id])

    async def test_failed_direct_compile_writes_failed_status_and_refunds(
        self, db_session: AsyncSession
    ):
        user_id = await _user(db_session)
        job_id = f"srctruth_failed_{uuid.uuid4().hex}"
        result = SimpleNamespace(
            success=False,
            job_id=job_id,
            message="latex error",
            compilation_time=0.5,
            pdf_size=None,
            log_output="! Undefined control sequence.",
        )
        try:
            with (
                patch("app.api.routes._resolve_user_plan", AsyncMock(return_value="pro")),
                patch(
                    "app.api.routes.entitlement_service.enforce_quota",
                    AsyncMock(return_value="ticket"),
                ),
                patch(
                    "app.api.routes.entitlement_service.refund_quota",
                    AsyncMock(),
                ) as refund,
                patch(
                    "app.api.routes.latex_service.validate_latex_content",
                    return_value=True,
                ),
                patch(
                    "app.api.routes.latex_service.compile_latex",
                    AsyncMock(return_value=result),
                ),
                patch("app.api.routes._record_direct_compile_job_owner", AsyncMock()),
            ):
                returned = await api_routes.compile_latex_endpoint(
                    latex_content="\\documentclass{article}\\begin{document}x\\end{document}",
                    file=None,
                    user_id=user_id,
                    db=db_session,
                )
            assert returned is result
            refund.assert_awaited_once_with("ticket")
            status_value = (
                await db_session.execute(
                    text("SELECT status FROM compilations WHERE job_id = :job"),
                    {"job": job_id},
                )
            ).scalar_one()
            assert status_value == "failed"
            event = (
                await db_session.execute(
                    text(
                        "SELECT event_metadata FROM usage_analytics "
                        "WHERE action = 'compile' AND event_metadata->>'compilation_id' = :job"
                    ),
                    {"job": job_id},
                )
            ).scalar_one()
            assert event["status"] == "failed"
            assert event["event_id"] == f"compile:{job_id}"
        finally:
            await _cleanup(db_session, [user_id])

    async def test_async_admission_row_is_reconciled_not_duplicated(
        self, db_session: AsyncSession
    ):
        """The job path's 'processing' row keeps one identity when finalized."""
        user_id = await _user(db_session)
        job_id = f"srctruth_async_{uuid.uuid4().hex}"
        await db_session.execute(
            text(
                "INSERT INTO compilations (id, user_id, job_id, status) "
                "VALUES (:id, :uid, :job, 'processing')"
            ),
            {"id": str(uuid.uuid4()), "uid": user_id, "job": job_id},
        )
        await db_session.commit()
        result = SimpleNamespace(
            success=True,
            job_id=job_id,
            message="ok",
            compilation_time=2.0,
            pdf_size=1024,
            log_output=None,
        )
        try:
            await api_routes._record_direct_compile(
                db_session, user_id=user_id, plan="free", result=result
            )
            rows = (
                await db_session.execute(
                    text("SELECT count(*) FROM compilations WHERE job_id = :job"),
                    {"job": job_id},
                )
            ).scalar_one()
            assert rows == 1
            status_value = (
                await db_session.execute(
                    text("SELECT status FROM compilations WHERE job_id = :job"),
                    {"job": job_id},
                )
            ).scalar_one()
            assert status_value == "completed"
            events = (
                await db_session.execute(
                    text(
                        "SELECT count(*) FROM usage_analytics "
                        "WHERE action = 'compile' AND event_metadata->>'compilation_id' = :job"
                    ),
                    {"job": job_id},
                )
            ).scalar_one()
            assert events == 1
        finally:
            await _cleanup(db_session, [user_id])


# --------------------------------------------------------------------------- #
# #2302 — paid is a settled payment, not a subscription status                #
# --------------------------------------------------------------------------- #


class TestPaidDefinition:
    async def test_zero_payments_means_zero_paid_conversions(
        self, db_session: AsyncSession
    ):
        baseline = await analytics_service.get_system_analytics(db_session, days=1)
        user_id = await _user(db_session)
        try:
            await _subscription(db_session, user_id=user_id, status="active")
            after = await analytics_service.get_system_analytics(db_session, days=1)
            assert after["paid_conversions"] == baseline["paid_conversions"]
            assert after["comped_subscriptions"] >= 1
            assert after["definitions"]["paid_conversion"].startswith(
                "distinct users with at least one settled payment"
            )
        finally:
            await _cleanup(db_session, [user_id])

    async def test_one_settled_payment_counts_at_most_once(
        self, db_session: AsyncSession
    ):
        baseline = await analytics_service.get_system_analytics(db_session, days=1)
        user_id = await _user(db_session)
        try:
            subscription_id = await _subscription(
                db_session, user_id=user_id, status="active"
            )
            await _payment(
                db_session,
                user_id=user_id,
                subscription_id=subscription_id,
                status="paid",
            )
            # A duplicate settled payment for the same user must not double count.
            await _payment(
                db_session,
                user_id=user_id,
                subscription_id=subscription_id,
                status="captured",
            )
            after = await analytics_service.get_system_analytics(db_session, days=1)
            assert after["paid_conversions"] - baseline["paid_conversions"] == 1
        finally:
            await _cleanup(db_session, [user_id])

    async def test_paid_counts_agree_across_dashboards(
        self, db_session: AsyncSession
    ):
        now = datetime.now(timezone.utc)
        start = now - timedelta(minutes=2)
        end = now + timedelta(minutes=2)
        baseline_system = await analytics_service.get_system_analytics(db_session, days=1)
        baseline_funnel = await analytics_service.get_conversion_funnel(db_session, days=1)
        baseline_landing = await _overall_summary(db_session, start, end)
        baseline_checkout = await checkout_funnel_service.funnel(
            db_session, days=1, now=end
        )
        baseline_trial = await trial_attribution_snapshot(db_session, days=1)

        paid_user = await _user(db_session)
        comped_user = await _user(db_session)
        try:
            paid_subscription = await _subscription(
                db_session, user_id=paid_user, plan_id="pro"
            )
            await _payment(
                db_session,
                user_id=paid_user,
                amount=59900,
                subscription_id=paid_subscription,
            )
            await _subscription(db_session, user_id=comped_user, plan_id="team")

            system = await analytics_service.get_system_analytics(db_session, days=1)
            funnel = await analytics_service.get_conversion_funnel(db_session, days=1)
            landing = await _overall_summary(db_session, start, end)
            checkout = await checkout_funnel_service.funnel(db_session, days=1, now=end)
            trial = await trial_attribution_snapshot(db_session, days=1)

            assert system["paid_conversions"] - baseline_system["paid_conversions"] == 1
            assert funnel["funnel_steps"]["subscriptions"] - baseline_funnel["funnel_steps"]["subscriptions"] == 1
            assert landing["funnel_steps"]["subscriptions"] - baseline_landing["funnel_steps"]["subscriptions"] == 1
            assert checkout["reconciliation"]["paid"] - baseline_checkout["reconciliation"]["paid"] == 1
            assert trial["reconciliation"]["period_paid_users"] - baseline_trial["reconciliation"]["period_paid_users"] == 1

            # The comped team subscription is labelled, never sold as a paid one.
            assert system["comped_subscriptions"] - baseline_system["comped_subscriptions"] == 1
            assert checkout["reconciliation"]["comped"] - baseline_checkout["reconciliation"]["comped"] == 1
        finally:
            await _cleanup(db_session, [paid_user, comped_user])


# --------------------------------------------------------------------------- #
# #2303 — MRR/active subscriptions derive from current rows                   #
# --------------------------------------------------------------------------- #


class TestSubscriptionTruth:
    async def test_mrr_and_plan_mix_use_current_subscriptions_without_history(
        self, db_session: AsyncSession
    ):
        now = datetime.now(timezone.utc)
        user_ids: list[str] = []
        plans = ("pro", "pro_annual", "weekly", "basic", "student")
        try:
            baseline = await subscription_analytics(db_session, days=365, now=now)
            baseline_revenue = await revenue_analytics(
                db_session,
                period_start=now - timedelta(days=1),
                period_end=now + timedelta(days=1),
                now=now,
            )
            for plan_id in plans:
                user_id = await _user(db_session)
                user_ids.append(user_id)
                subscription_id = await _subscription(
                    db_session,
                    user_id=user_id,
                    plan_id=plan_id,
                    amount=59900,
                )
                await _payment(
                    db_session,
                    user_id=user_id,
                    subscription_id=subscription_id,
                    amount=59900,
                )

            past_due_user = await _user(db_session)
            user_ids.append(past_due_user)
            await _subscription(
                db_session, user_id=past_due_user, plan_id="pro", status="past_due"
            )
            cancelled_user = await _user(db_session)
            user_ids.append(cancelled_user)
            await _subscription(
                db_session, user_id=cancelled_user, plan_id="pro", status="cancelled"
            )
            comped_user = await _user(db_session)
            user_ids.append(comped_user)
            await _subscription(db_session, user_id=comped_user, plan_id="team")

            body = await subscription_analytics(
                db_session, days=365, now=now
            )
            summary = body["summary"]
            expected_mrr = sum(
                monthly_amount(plan_id, 59900) for plan_id in plans
            )
            mrr_delta = summary["mrr_minor"] - baseline["summary"]["mrr_minor"]
            assert mrr_delta == expected_mrr
            assert summary["mrr_minor"] > 0
            assert body["mrr_source"] == "current_subscriptions"
            assert body["reconciliation"]["plan_mix_matches_current"] is True
            assert body["reconciliation"]["mrr_matches_current"] is True
            baseline_classification = baseline.get("classification", {})
            assert body["classification"]["past_due"] > baseline_classification.get("past_due", 0)
            assert body["classification"]["cancelled"] > baseline_classification.get("cancelled", 0)
            assert body["classification"]["comped"] > baseline_classification.get("comped", 0)
            assert {row["plan_id"] for row in body["plan_mix"]} >= set(plans)

            revenue = await revenue_analytics(
                db_session,
                period_start=now - timedelta(days=1),
                period_end=now + timedelta(days=1),
                now=now,
            )
            # Both dashboards normalize the same catalog/quote to one MRR.
            assert (
                revenue["mrr_minor"] - baseline_revenue["mrr_minor"]
                == mrr_delta
            )
            assert (
                revenue["active_subscriptions"] - baseline_revenue["active_subscriptions"]
                == summary["billable_active_subscriptions"]
                - baseline["summary"].get("billable_active_subscriptions", 0)
            )
            assert revenue["comped_subscriptions"] - baseline_revenue["comped_subscriptions"] == 1
            assert revenue["subscription_classification"]["comped"] - baseline_revenue["subscription_classification"]["comped"] == 1
        finally:
            await _cleanup(db_session, user_ids)


# --------------------------------------------------------------------------- #
# #2304 — internal/test cohort excluded by default, includable on request     #
# --------------------------------------------------------------------------- #


class TestCohortExclusion:
    async def test_default_kpis_exclude_test_accounts_and_toggle_includes_them(
        self, db_session: AsyncSession
    ):
        now = datetime.now(timezone.utc)
        real_user = ""
        test_user = ""
        try:
            baseline_default = await analytics_service.get_system_analytics(
                db_session, days=1, include_internal=False
            )
            baseline_included = await analytics_service.get_system_analytics(
                db_session, days=1, include_internal=True
            )
            real_user = await _user(db_session)
            test_user = await _test_user(db_session)
            for user_id in (real_user, test_user):
                await db_session.execute(
                    text(
                        "INSERT INTO compilations (id, user_id, job_id, status, created_at) "
                        "VALUES (:id, :uid, :job, 'completed', :created)"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "uid": user_id,
                        "job": f"srctruth_cohort_{uuid.uuid4().hex}",
                        "created": now,
                    },
                )
                await db_session.execute(
                    text(
                        "INSERT INTO usage_analytics "
                        "(id, user_id, action, event_metadata, is_test_event, created_at) "
                        "VALUES (:id, :uid, 'feature_usage', '{}', false, :created)"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "uid": user_id,
                        "created": now,
                    },
                )
            await db_session.commit()

            default = await analytics_service.get_system_analytics(
                db_session, days=1, include_internal=False
            )
            included = await analytics_service.get_system_analytics(
                db_session, days=1, include_internal=True
            )
            assert default["total_users"] - baseline_default["total_users"] == 1
            assert included["total_users"] - baseline_included["total_users"] == 2
            assert default["new_users"] - baseline_default["new_users"] == 1
            assert included["new_users"] - baseline_included["new_users"] == 2
            assert default["total_compilations"] - baseline_default["total_compilations"] == 1
            assert included["total_compilations"] - baseline_included["total_compilations"] == 2
            assert default["cohort"]["include_test_accounts"] is False
            assert included["cohort"]["include_test_accounts"] is True
            assert included["cohort"]["excluded_test_accounts"] >= 1
            assert (
                included["total_users"] - default["total_users"]
                == default["cohort"]["excluded_test_accounts"]
            )
        finally:
            await _cleanup(
                db_session, [user_id for user_id in (real_user, test_user) if user_id]
            )

    async def test_admin_routes_accept_the_include_internal_toggle(
        self, client, db_session: AsyncSession
    ):
        headers, admin_id = await _admin_headers(db_session)
        try:
            overview = await client.get(
                "/analytics/admin/overview?days=1&include_internal=true",
                headers=headers,
            )
            assert overview.status_code == 200, overview.text
            assert (
                overview.json()["system"]["cohort"]["include_test_accounts"] is True
            )
            assert (
                overview.json()["conversion_funnel"]["cohort"][
                    "include_test_accounts"
                ]
                is True
            )

            daily = await client.get(
                "/admin/analytics/daily-metrics?days=1&include_internal=true",
                headers=headers,
            )
            assert daily.status_code == 200, daily.text
            assert daily.json()["cohort"]["include_test_accounts"] is True
            assert daily.json()["source"] == "base_tables"

            checkout = await client.get(
                "/admin/billing/checkout-funnel?days=1&include_internal=true",
                headers=headers,
            )
            assert checkout.status_code == 200, checkout.text
            assert checkout.json()["cohort"]["include_test_accounts"] is True
        finally:
            await _cleanup(db_session, [admin_id])


# --------------------------------------------------------------------------- #
# #2305 — one refund-attribution policy across Revenue/Analytics/rollup      #
# --------------------------------------------------------------------------- #


class TestRefundAttribution:
    async def test_cross_period_refund_agrees_on_net_revenue(
        self, db_session: AsyncSession
    ):
        now = datetime.now(timezone.utc)
        user_id = await _user(db_session)
        try:
            baseline_analytics = await analytics_service.get_system_analytics(
                db_session, days=3
            )
            baseline_revenue = await revenue_analytics(
                db_session,
                period_start=now - timedelta(days=3),
                period_end=now,
                now=now,
            )
            baseline_daily = await admin_daily_metrics_service.daily_metrics_report(
                db_session, days=3, now=now
            )

            payment_id = await _payment(
                db_session,
                user_id=user_id,
                amount=100000,
                created_at=now - timedelta(days=10),
            )
            await db_session.execute(
                text(
                    "INSERT INTO payment_refunds "
                    "(id, payment_id, provider, provider_refund_id, amount, currency, status, created_at) "
                    "VALUES (:id, :payment_id, 'dodo', :provider_refund, 30000, 'INR', 'succeeded', :created)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "payment_id": payment_id,
                    "provider_refund": f"refund_{uuid.uuid4().hex[:16]}",
                    "created": now - timedelta(days=1),
                },
            )
            await db_session.commit()

            analytics = await analytics_service.get_system_analytics(db_session, days=3)
            revenue = await revenue_analytics(
                db_session,
                period_start=now - timedelta(days=3),
                period_end=now,
                now=now,
            )
            daily = await admin_daily_metrics_service.daily_metrics_report(
                db_session, days=3, now=now
            )

            # Payment is outside the window; only the refund applies, and it
            # lands on the refund date in all three surfaces.
            analytics_delta = (
                analytics["total_revenue_inr"] - baseline_analytics["total_revenue_inr"]
            )
            revenue_refund_delta = (
                revenue["refunded_minor"] - baseline_revenue["refunded_minor"]
            )
            revenue_gross_delta = (
                revenue["gross_revenue_minor"] - baseline_revenue["gross_revenue_minor"]
            )
            revenue_net_delta = (
                revenue["net_revenue_minor"] - baseline_revenue["net_revenue_minor"]
            )
            daily_refund_delta = (
                daily["totals"]["refunds_inr"] - baseline_daily["totals"]["refunds_inr"]
            )
            daily_net_delta = (
                daily["totals"]["revenue_inr"] - baseline_daily["totals"]["revenue_inr"]
            )

            assert analytics_delta == pytest.approx(-300.0)
            assert revenue_refund_delta == 30000
            assert revenue_gross_delta == 0
            assert revenue_net_delta == -30000
            assert daily_refund_delta == pytest.approx(300.0)
            assert daily_net_delta == pytest.approx(-300.0)
            assert revenue_net_delta / 100 == pytest.approx(analytics_delta, abs=0.01)
            assert daily_net_delta == pytest.approx(analytics_delta, abs=0.01)
            assert revenue["reconciliation"]["refund_attribution_policy"] == "refund_date"
            assert daily["definitions"]["refund_attribution_policy"] == "refund_date"
        finally:
            await _cleanup(db_session, [user_id])

    async def test_failed_refund_and_failed_payment_never_move_revenue(
        self, db_session: AsyncSession
    ):
        now = datetime.now(timezone.utc)
        user_id = await _user(db_session)
        try:
            baseline_analytics = await analytics_service.get_system_analytics(
                db_session, days=1
            )
            baseline_revenue = await revenue_analytics(
                db_session,
                period_start=now - timedelta(days=1),
                period_end=now,
                now=now,
            )
            baseline_daily = await admin_daily_metrics_service.daily_metrics_report(
                db_session, days=1, now=now
            )

            payment_id = await _payment(
                db_session, user_id=user_id, amount=50000, created_at=now
            )
            await _payment(
                db_session,
                user_id=user_id,
                amount=80000,
                status="failed",
                created_at=now,
            )
            await db_session.execute(
                text(
                    "INSERT INTO payment_refunds "
                    "(id, payment_id, provider, provider_refund_id, amount, currency, status, created_at) "
                    "VALUES (:id, :payment_id, 'dodo', :provider_refund, 10000, 'INR', 'failed', :created)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "payment_id": payment_id,
                    "provider_refund": f"refund_{uuid.uuid4().hex[:16]}",
                    "created": now,
                },
            )
            await db_session.commit()

            analytics = await analytics_service.get_system_analytics(db_session, days=1)
            revenue = await revenue_analytics(
                db_session,
                period_start=now - timedelta(days=1),
                period_end=now,
                now=now,
            )
            daily = await admin_daily_metrics_service.daily_metrics_report(
                db_session, days=1, now=now
            )

            assert analytics["total_revenue_inr"] - baseline_analytics["total_revenue_inr"] == pytest.approx(500.0)
            assert revenue["gross_revenue_minor"] - baseline_revenue["gross_revenue_minor"] == 50000
            assert revenue["refunded_minor"] == baseline_revenue["refunded_minor"]
            assert revenue["net_revenue_minor"] - baseline_revenue["net_revenue_minor"] == 50000
            assert daily["totals"]["gross_revenue_inr"] - baseline_daily["totals"]["gross_revenue_inr"] == pytest.approx(500.0)
            assert daily["totals"]["refunds_inr"] == baseline_daily["totals"]["refunds_inr"]
            assert daily["totals"]["revenue_inr"] - baseline_daily["totals"]["revenue_inr"] == pytest.approx(500.0)
        finally:
            await _cleanup(db_session, [user_id])


# --------------------------------------------------------------------------- #
# #2318 — chargebacks agree between Revenue and Analytics                     #
# --------------------------------------------------------------------------- #


class TestChargebackTruth:
    async def test_chargebacks_deduct_once_in_analytics_revenue_and_daily(
        self, db_session: AsyncSession
    ):
        now = datetime.now(timezone.utc)
        anchor = now - timedelta(days=1)
        window_start = now - timedelta(days=3)
        user_id = await _user(db_session)
        dispute_ids: list[str] = []
        try:
            payment_id = await _payment(
                db_session, user_id=user_id, amount=50000, created_at=anchor
            )
            provider_payment_id = (
                await db_session.execute(
                    text("SELECT provider_payment_id FROM payments WHERE id = :id"),
                    {"id": payment_id},
                )
            ).scalar_one()

            baseline_system = await analytics_service.get_system_analytics(
                db_session, days=3
            )
            baseline_timeseries = await analytics_service.get_admin_timeseries(
                db_session, days=3
            )
            baseline_revenue = await revenue_analytics(
                db_session,
                period_start=window_start,
                period_end=now,
                now=now,
            )
            baseline_daily = await admin_daily_metrics_service.daily_metrics_report(
                db_session, days=3, now=now
            )

            # A retried/superseded dispute lifecycle must deduct exactly once.
            for index, event_type in enumerate(("dispute.opened", "dispute.lost")):
                event_id = str(uuid.uuid4())
                dispute_ids.append(event_id)
                await db_session.execute(
                    text(
                        "INSERT INTO billing_webhook_events "
                        "(id, provider, event_id, event_type, event_resource_id, "
                        "payload_sha256, status, attempts, received_at) "
                        "VALUES (:id, 'dodo', :event_id, :event_type, :resource, "
                        ":digest, 'processed', 1, :received)"
                    ),
                    {
                        "id": event_id,
                        "event_id": f"evt_{uuid.uuid4().hex[:16]}",
                        "event_type": event_type,
                        "resource": provider_payment_id,
                        "digest": "a" * 64,
                        "received": anchor + timedelta(milliseconds=index),
                    },
                )
            await db_session.commit()

            system = await analytics_service.get_system_analytics(db_session, days=3)
            timeseries = await analytics_service.get_admin_timeseries(
                db_session, days=3
            )
            revenue = await revenue_analytics(
                db_session,
                period_start=window_start,
                period_end=now,
                now=now,
            )
            daily = await admin_daily_metrics_service.daily_metrics_report(
                db_session, days=3, now=now
            )

            assert (
                system["chargebacks_inr"] - baseline_system["chargebacks_inr"]
                == pytest.approx(500.0)
            )
            assert system["chargebacks_count"] - baseline_system["chargebacks_count"] == 1
            assert (
                system["total_revenue_inr"] - baseline_system["total_revenue_inr"]
                == pytest.approx(-500.0)
            )

            # Revenue keeps refunds and chargebacks separate: gross/refunded are
            # unchanged, while the net-after-chargebacks view drops by 500.
            assert revenue["chargebacks_minor"] - baseline_revenue["chargebacks_minor"] == 50000
            assert revenue["net_revenue_minor"] - baseline_revenue["net_revenue_minor"] == 0
            assert (
                revenue["net_revenue_after_chargebacks_minor"]
                - baseline_revenue["net_revenue_after_chargebacks_minor"]
                == -50000
            )

            timeseries_chargebacks = sum(
                point["chargebacks_inr"] for point in timeseries
            ) - sum(point["chargebacks_inr"] for point in baseline_timeseries)
            timeseries_net = sum(point["revenue_inr"] for point in timeseries) - sum(
                point["revenue_inr"] for point in baseline_timeseries
            )
            assert timeseries_chargebacks == pytest.approx(500.0)
            assert timeseries_net == pytest.approx(-500.0)

            assert (
                daily["totals"]["chargebacks_inr"]
                - baseline_daily["totals"]["chargebacks_inr"]
                == pytest.approx(500.0)
            )
            assert (
                daily["totals"]["revenue_inr"]
                - baseline_daily["totals"]["revenue_inr"]
                == pytest.approx(-500.0)
            )
            # The cross-dashboard contract: Revenue's net-after-chargebacks
            # movement equals the Analytics revenue KPI movement.
            assert (
                revenue["net_revenue_after_chargebacks_minor"]
                - baseline_revenue["net_revenue_after_chargebacks_minor"]
            ) / 100 == pytest.approx(
                system["total_revenue_inr"] - baseline_system["total_revenue_inr"],
                abs=0.01,
            )
        finally:
            if dispute_ids:
                await db_session.execute(
                    text("DELETE FROM billing_webhook_events WHERE id = ANY(CAST(:ids AS uuid[]))"),
                    {"ids": dispute_ids},
                )
                await db_session.commit()
            await _cleanup(db_session, [user_id])


# --------------------------------------------------------------------------- #
# #2306 — trial conversion is converted / eligible, capped at 100%           #
# --------------------------------------------------------------------------- #


class TestTrialConversion:
    async def test_three_trials_one_paid_is_33_percent(
        self, db_session: AsyncSession
    ):
        now = datetime.now(timezone.utc)
        # A far-future window isolates the fixture from every other suite.
        anchor = now + timedelta(days=400)
        start = anchor - timedelta(minutes=1)
        end = anchor + timedelta(minutes=1)
        user_ids: list[str] = []
        try:
            paid_user = await _user(db_session)
            user_ids.append(paid_user)
            # Three eligible trials; exactly one has a paid attribution.
            await _trial(db_session, created_at=anchor, user_id=paid_user)
            await _trial(db_session, created_at=anchor, user_id=None)
            await _trial(db_session, created_at=anchor, user_id=None)

            converted, eligible = await analytics_service._trial_conversion_counts(
                db_session, start=start, end=end, include_internal=False
            )
            assert eligible >= 3
            assert converted == 1
            rate = analytics_service._trial_conversion_rate(converted, eligible)
            assert rate <= 100
            assert rate == pytest.approx(round(1 / eligible * 100, 2))

            system = await analytics_service.get_system_analytics(db_session, days=1)
            assert system["trial_conversions"] <= system["eligible_trials"]
            assert system["conversion_rate"] == pytest.approx(
                round(
                    system["trial_conversions"] / system["eligible_trials"] * 100, 2
                )
                if system["eligible_trials"]
                else 0.0
            )
            assert "converted trials / eligible trials" in system["definitions"][
                "trial_conversion"
            ]
            # The old users/trial ratio is retained under an honest label.
            assert "new_users_per_trial_device" in system
        finally:
            await _cleanup(db_session, user_ids)

    async def test_trial_conversion_cannot_exceed_one_hundred(self):
        assert analytics_service._trial_conversion_rate(3, 3) == 100.0
        assert analytics_service._trial_conversion_rate(0, 0) == 0.0
        assert analytics_service._trial_conversion_rate(1, 2) == 50.0
