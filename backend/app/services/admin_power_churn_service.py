"""Power-user vs churned-user cohort comparison (#2086, ``power_churn_v1``).

The report is observational and aggregate-only. It reuses the canonical
feature taxonomy from :mod:`admin_feature_adoption_service` and computes cohort
membership from fixed lookbacks that never change with the selected metric
window:

* qualifying activity: ``usage_analytics`` rows, completed compilations,
  optimizations and ``resumes.updated_at``;
* power: not churned, >=5 distinct UTC ISO weeks with activity and >=3 distinct
  allowlisted features in the trailing 84 days;
* churned: paid cancellation in ``subscription_history`` within the trailing
  90 days OR 30-day inactivity from the latest qualifying activity
  (``users.created_at`` fallback; accounts younger than 30 days are not
  inactive-churned). Churn takes precedence over power.

The ``days`` parameter (7/30/90) only changes the metric observation window.
Cohorts and plan cells below five accounts are suppressed without leaking
counts, rates or differences. No per-user id, label or free-text note/email
body is selected or returned.
"""

from __future__ import annotations

import math
import statistics
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import String, and_, cast, func, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import models
from .admin_feature_adoption_service import (
    SUBSCRIPTION_STATUSES,
    canonical_feature_expression,
    plan_bucket,
)
from .analytics_definitions import (
    MAX_REPORT_DAYS,
    cohort_context,
    exclude_internal_user,
    utc_day_window,
)

User = models.User
Subscription = models.Subscription
SubscriptionHistory = models.SubscriptionHistory
UsageAnalytics = models.UsageAnalytics
Compilation = models.Compilation
Optimization = models.Optimization
Resume = models.Resume
AdminUserNote = models.AdminUserNote
AdminUserTag = models.AdminUserTag
AdminRefundRequest = models.AdminRefundRequest
Payment = models.Payment
AdminAuditLog = models.AdminAuditLog

DEFINITION_VERSION = "power_churn_v1"
MIN_COHORT_SIZE = 5
MAX_METRIC_DAYS = MAX_REPORT_DAYS
POWER_LOOKBACK_DAYS = 84
POWER_MIN_ACTIVE_WEEKS = 5
POWER_MIN_FEATURES = 3
CHURN_PAID_CANCELLATION_LOOKBACK_DAYS = 90
CHURN_INACTIVITY_DAYS = 30
Z_95 = 1.959963984540054

COHORT_KEYS = ("power", "churned")
COHORT_LABELS = {"power": "Power users", "churned": "Churned users"}

# Paid plans/states for cancellation. ``expired``, ``refunded`` and
# ``cancel_scheduled`` are deliberately not paid cancellations.
PAID_CANCELLATION_PREVIOUS_STATUSES = (
    "active",
    "cancel_scheduled",
    "past_due",
    "on_hold",
    "paused",
)
NONPAID_PLAN_IDS = ("", "free", "trial", "trialing", "unknown")

CORE_FEATURE_KEYS = frozenset({"compile", "llm_optimize", "exports"})
AI_FEATURE_KEYS = frozenset(
    {
        "llm_optimize",
        "ai_writing",
        "cover_letters",
        "interview_prep",
        "ats_deep",
        "batch_tailor",
        "ai_import_github",
        "ai_import_url",
        "ai_import_linkedin",
    }
)
PLAN_LABELS = {
    "free": "Free",
    "basic": "Basic",
    "pro": "Pro",
    "byok": "BYOK",
    "team": "Team",
}


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _pct(numerator: int, denominator: int) -> float:
    return round((numerator / denominator) * 100, 2) if denominator else 0.0


def _median(values: Iterable[float]) -> float | None:
    concrete = [float(value) for value in values]
    return round(float(statistics.median(concrete)), 2) if concrete else None


def _mean(values: Iterable[float]) -> float:
    concrete = [float(value) for value in values]
    return round(sum(concrete) / len(concrete), 2) if concrete else 0.0


def wilson_interval(successes: int, trials: int, z: float = Z_95) -> tuple[float, float] | None:
    """Wilson score 95% interval for a binomial proportion (0..1)."""
    if trials <= 0:
        return None
    p = max(0.0, min(1.0, successes / trials))
    z2 = z * z
    denominator = 1.0 + z2 / trials
    center = (p + z2 / (2.0 * trials)) / denominator
    margin = (z / denominator) * math.sqrt(
        (p * (1.0 - p) / trials) + (z2 / (4.0 * trials * trials))
    )
    return max(0.0, center - margin), min(1.0, center + margin)


def newcombe_difference_interval(
    successes_a: int,
    trials_a: int,
    successes_b: int,
    trials_b: int,
    z: float = Z_95,
) -> tuple[float, float] | None:
    """Newcombe hybrid-score 95% interval for ``p_a - p_b`` (0..1 scale)."""
    if trials_a <= 0 or trials_b <= 0:
        return None
    interval_a = wilson_interval(successes_a, trials_a, z)
    interval_b = wilson_interval(successes_b, trials_b, z)
    if interval_a is None or interval_b is None:
        return None
    p_a = successes_a / trials_a
    p_b = successes_b / trials_b
    l_a, u_a = interval_a
    l_b, u_b = interval_b
    lower = (p_a - p_b) - math.sqrt((p_a - l_a) ** 2 + (u_b - p_b) ** 2)
    upper = (p_a - p_b) + math.sqrt((u_a - p_a) ** 2 + (p_b - l_b) ** 2)
    return max(-1.0, lower), min(1.0, upper)


def _ci_pct(successes: int, trials: int) -> list[float] | None:
    interval = wilson_interval(successes, trials)
    if interval is None:
        return None
    return [round(interval[0] * 100, 2), round(interval[1] * 100, 2)]


def _split_csv(value: str | None) -> list[str]:
    if value is None:
        return []
    return [item.strip().lower() for item in value.split(",") if item.strip()]


def _plan_values(selected: list[str]) -> list[str]:
    from ..core.config import PLAN_FAMILY_ALIASES

    values: set[str] = set()
    for item in selected:
        values.add(item)
        if item in PLAN_FAMILY_ALIASES.values():
            values.update(
                alias for alias, family in PLAN_FAMILY_ALIASES.items() if family == item
            )
    return sorted(values)


def _plan_label(key: str) -> str:
    return PLAN_LABELS.get(key, key.replace("_", " ").title())


def _definitions(metric_days: int) -> dict[str, str]:
    return {
        "definition_version": DEFINITION_VERSION,
        "qualifying_activity": (
            "usage_analytics rows, completed compilations (compilations.status = 'completed'), "
            "optimizations, and resumes.updated_at. Internal/test accounts (users.is_test_account) "
            "and internal/test events are excluded unless include_internal=true; anonymous rows are "
            "always excluded."
        ),
        "power": (
            "A non-churned account with at least 5 distinct UTC ISO weeks containing qualifying "
            "activity AND at least 3 distinct allowlisted canonical features (shared feature registry "
            "taxonomy) in the fixed trailing 84-day qualification lookback."
        ),
        "churned": (
            "A paid cancellation in subscription_history within the trailing 90 days OR 30-day "
            "inactivity from the latest qualifying activity (users.created_at fallback when no "
            "qualifying activity exists). Accounts younger than 30 days are not inactive-churned. "
            "expired, refunded and cancel_scheduled events are not paid cancellations. Churn takes "
            "precedence over power classification."
        ),
        "churn_precedence": "Churned classification is evaluated first; a churned account is never emitted as power.",
        "metric_window": (
            f"days={metric_days} controls only the metric observation window. Cohort denominators "
            "and classification lookbacks (84d qualification, 90d paid cancellation, 30d inactivity) "
            "stay fixed."
        ),
        "feature_breadth": (
            "Mean and median distinct allowlisted canonical features per cohort account in the metric "
            "window (zero for accounts with no canonical feature event in the window)."
        ),
        "feature_depth": (
            "Mean and median allowlisted canonical feature events per cohort account in the metric "
            "window (zero for accounts with no canonical feature event in the window)."
        ),
        "activation": (
            "Median days from users.created_at to the first core-value event (earliest completed "
            "compilation, optimization, or core feature/export event such as compile, llm_optimize "
            "or exports). Percentages use the cohort denominator and the within-7-day percentage is "
            "also reported among activated accounts."
        ),
        "plan_mix": "Current subscription-derived plan bucket shares; plan cells below 5 accounts have counts and shares suppressed.",
        "ai_usage": (
            "Accounts with at least one optimization row or canonical AI feature event in the metric "
            "window; event counts are optimizations plus canonical AI feature events."
        ),
        "exports": (
            "Accounts with at least one export usage_analytics event (action matching export) or "
            "canonical exports feature event in the metric window."
        ),
        "support_signals": (
            "First-party support metadata in the metric window: active admin notes, active admin tags, "
            "refund/goodwill requests linked to the account's payments, and allowlisted support audit "
            "actions. Note bodies, reasons, email addresses and email content are never selected or returned."
        ),
        "confidence_intervals": (
            "Wilson 95% score intervals for cohort proportions and Newcombe hybrid-score 95% intervals "
            "for proportions differences between power and churned cohorts only when both cohorts are "
            "visible (each n>=5). Continuous metrics are descriptive only and carry no interval."
        ),
        "causality": "Observational, correlational comparison only. No causal claims are supported or made.",
        "suppression": (
            "Cohorts with fewer than 5 accounts are suppressed entirely: counts, rates, plan mix and "
            "differences are withheld. Plan cells below 5 accounts have their counts suppressed."
        ),
    }


class AdminPowerChurnService:
    async def snapshot(
        self,
        db: AsyncSession,
        *,
        days: int = 30,
        plan: str | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        """Return the ``power_churn_v1`` power vs churned cohort comparison."""
        days = max(1, min(int(days or 30), MAX_METRIC_DAYS))
        start_day, end_day, metric_start_at, metric_end_at, metric_days = utc_day_window(days)
        now = datetime.now(timezone.utc)

        selected_plans = sorted(set(_split_csv(plan)))
        if len(selected_plans) > 25:
            raise ValueError("at most 25 plans can be selected")
        plan_filter = _plan_values(selected_plans) if selected_plans else None

        latest_subscription = (
            select(Subscription.user_id, Subscription.plan_id)
            .where(Subscription.status.in_(SUBSCRIPTION_STATUSES))
            .distinct(Subscription.user_id)
            .order_by(
                Subscription.user_id,
                Subscription.current_period_end.desc().nulls_last(),
                Subscription.created_at.desc(),
            )
            .subquery("pc_latest_subscription")
        )
        plan_expr = func.lower(
            func.coalesce(
                latest_subscription.c.plan_id,
                User.subscription_plan,
                "free",
            )
        )
        user_conditions: list[Any] = [User.created_at < metric_end_at]
        internal_filter = exclude_internal_user(User.id, include_internal=include_internal)
        if internal_filter is not None:
            user_conditions.append(internal_filter)
        if plan_filter:
            user_conditions.append(plan_expr.in_(plan_filter))

        base_users = (
            select(
                User.id.label("user_id"),
                User.created_at.label("created_at"),
                plan_expr.label("plan_id"),
            )
            .select_from(User)
            .outerjoin(
                latest_subscription,
                latest_subscription.c.user_id == User.id,
            )
            .where(*user_conditions)
            .subquery("pc_users")
        )

        user_rows = (
            await db.execute(
                select(
                    base_users.c.user_id,
                    base_users.c.created_at,
                    base_users.c.plan_id,
                )
            )
        ).all()
        users: dict[str, dict[str, Any]] = {}
        for row in user_rows:
            created_at = _utc(row.created_at) or now
            users[str(row.user_id)] = {
                "created_at": created_at,
                "plan": plan_bucket(row.plan_id),
            }

        # ---------------------------------------------------------------- #
        # Cohort qualification (fixed lookbacks independent of metric days)
        # ---------------------------------------------------------------- #
        q_start = now - timedelta(days=POWER_LOOKBACK_DAYS)
        event_filter = []
        if not include_internal:
            event_filter.append(UsageAnalytics.is_test_event.is_(False))

        week_rows: list[Any] = []
        latest_rows: list[Any] = []
        feature_count_rows: list[Any] = []
        paid_cancel_rows: list[Any] = []
        if users:
            activity_parts = [
                select(
                    base_users.c.user_id.label("user_id"),
                    UsageAnalytics.created_at.label("ts"),
                )
                .select_from(UsageAnalytics)
                .join(base_users, base_users.c.user_id == UsageAnalytics.user_id)
                .where(
                    UsageAnalytics.created_at >= q_start,
                    UsageAnalytics.created_at <= now,
                    *event_filter,
                ),
                select(
                    base_users.c.user_id.label("user_id"),
                    Compilation.created_at.label("ts"),
                )
                .select_from(Compilation)
                .join(base_users, base_users.c.user_id == Compilation.user_id)
                .where(
                    Compilation.status == "completed",
                    Compilation.created_at >= q_start,
                    Compilation.created_at <= now,
                ),
                select(
                    base_users.c.user_id.label("user_id"),
                    Optimization.created_at.label("ts"),
                )
                .select_from(Optimization)
                .join(base_users, base_users.c.user_id == Optimization.user_id)
                .where(
                    Optimization.created_at >= q_start,
                    Optimization.created_at <= now,
                ),
                select(
                    base_users.c.user_id.label("user_id"),
                    Resume.updated_at.label("ts"),
                )
                .select_from(Resume)
                .join(base_users, base_users.c.user_id == Resume.user_id)
                .where(
                    Resume.updated_at >= q_start,
                    Resume.updated_at <= now,
                ),
            ]
            activity_union = union_all(*activity_parts).subquery("pc_activity")
            week_expr = func.date_trunc(
                "week", func.timezone("UTC", activity_union.c.ts)
            )
            week_rows = (
                await db.execute(
                    select(
                        activity_union.c.user_id,
                        func.count(func.distinct(week_expr)).label("active_weeks"),
                    ).group_by(activity_union.c.user_id)
                )
            ).all()

            latest_parts = [
                select(
                    base_users.c.user_id.label("user_id"),
                    func.max(UsageAnalytics.created_at).label("ts"),
                )
                .select_from(UsageAnalytics)
                .join(base_users, base_users.c.user_id == UsageAnalytics.user_id)
                .where(UsageAnalytics.created_at <= now, *event_filter)
                .group_by(base_users.c.user_id),
                select(
                    base_users.c.user_id.label("user_id"),
                    func.max(Compilation.created_at).label("ts"),
                )
                .select_from(Compilation)
                .join(base_users, base_users.c.user_id == Compilation.user_id)
                .where(
                    Compilation.status == "completed",
                    Compilation.created_at <= now,
                )
                .group_by(base_users.c.user_id),
                select(
                    base_users.c.user_id.label("user_id"),
                    func.max(Optimization.created_at).label("ts"),
                )
                .select_from(Optimization)
                .join(base_users, base_users.c.user_id == Optimization.user_id)
                .where(Optimization.created_at <= now)
                .group_by(base_users.c.user_id),
                select(
                    base_users.c.user_id.label("user_id"),
                    func.max(Resume.updated_at).label("ts"),
                )
                .select_from(Resume)
                .join(base_users, base_users.c.user_id == Resume.user_id)
                .where(Resume.updated_at <= now)
                .group_by(base_users.c.user_id),
            ]
            latest_union = union_all(*latest_parts).subquery("pc_latest")
            latest_rows = (
                await db.execute(
                    select(
                        latest_union.c.user_id,
                        func.max(latest_union.c.ts).label("latest_activity"),
                    ).group_by(latest_union.c.user_id)
                )
            ).all()

            canonical = canonical_feature_expression()
            feature_count_rows = (
                await db.execute(
                    select(
                        base_users.c.user_id,
                        func.count(func.distinct(canonical)).label("feature_count"),
                    )
                    .select_from(UsageAnalytics)
                    .join(base_users, base_users.c.user_id == UsageAnalytics.user_id)
                    .where(
                        UsageAnalytics.created_at >= q_start,
                        UsageAnalytics.created_at <= now,
                        canonical.is_not(None),
                        *event_filter,
                    )
                    .group_by(base_users.c.user_id)
                )
            ).all()

            effective_at = func.coalesce(
                SubscriptionHistory.effective_at, SubscriptionHistory.recorded_at
            )
            paid_cancel_condition = and_(
                SubscriptionHistory.event_type == "cancelled",
                SubscriptionHistory.status == "cancelled",
                or_(
                    SubscriptionHistory.previous_status.in_(
                        PAID_CANCELLATION_PREVIOUS_STATUSES
                    ),
                    and_(
                        SubscriptionHistory.previous_status.is_(None),
                        ~func.lower(func.coalesce(SubscriptionHistory.plan_id, "")).in_(
                            NONPAID_PLAN_IDS
                        ),
                    ),
                ),
            )
            paid_cancel_rows = (
                await db.execute(
                    select(SubscriptionHistory.user_id)
                    .join(
                        base_users,
                        base_users.c.user_id == SubscriptionHistory.user_id,
                    )
                    .where(
                        effective_at >= now - timedelta(days=CHURN_PAID_CANCELLATION_LOOKBACK_DAYS),
                        effective_at <= now,
                        paid_cancel_condition,
                    )
                    .group_by(SubscriptionHistory.user_id)
                )
            ).all()

        weeks_by_user = {str(row.user_id): int(row.active_weeks or 0) for row in week_rows}
        features_by_user = {
            str(row.user_id): int(row.feature_count or 0) for row in feature_count_rows
        }
        latest_by_user = {
            str(row.user_id): _utc(row.latest_activity)
            for row in latest_rows
            if row.latest_activity is not None
        }
        paid_cancelled_users = {str(row.user_id) for row in paid_cancel_rows}
        inactivity_cutoff = now - timedelta(days=CHURN_INACTIVITY_DAYS)
        account_age_cutoff = now - timedelta(days=CHURN_INACTIVITY_DAYS)

        cohort_ids: dict[str, list[str]] = {"power": [], "churned": []}
        for user_id, details in users.items():
            created_at = details["created_at"]
            latest_activity = latest_by_user.get(user_id) or created_at
            churn_reason: str | None = None
            if user_id in paid_cancelled_users:
                churn_reason = "paid_cancellation"
            elif created_at <= account_age_cutoff and latest_activity <= inactivity_cutoff:
                churn_reason = "inactive_30d"
            if churn_reason is not None:
                cohort_ids["churned"].append(user_id)
            elif (
                weeks_by_user.get(user_id, 0) >= POWER_MIN_ACTIVE_WEEKS
                and features_by_user.get(user_id, 0) >= POWER_MIN_FEATURES
            ):
                cohort_ids["power"].append(user_id)

        visible: dict[str, bool] = {
            key: len(cohort_ids[key]) >= MIN_COHORT_SIZE for key in COHORT_KEYS
        }
        visible_ids = {
            user_id
            for key in COHORT_KEYS
            if visible[key]
            for user_id in cohort_ids[key]
        }

        # ---------------------------------------------------------------- #
        # Metric-window queries (only needed when at least one cohort is visible)
        # ---------------------------------------------------------------- #
        breadth_by_user: dict[str, int] = {}
        depth_by_user: dict[str, int] = {}
        ai_feature_by_user: dict[str, int] = {}
        optimizations_by_user: dict[str, int] = {}
        exports_by_user: dict[str, int] = {}
        first_core_by_user: dict[str, datetime] = {}
        notes_by_user: dict[str, int] = {}
        tags_by_user: dict[str, int] = {}
        refunds_by_user: dict[str, int] = {}
        support_audit_by_user: dict[str, int] = {}

        if users and visible_ids:
            canonical = canonical_feature_expression()
            feature_rows = (
                await db.execute(
                    select(
                        base_users.c.user_id,
                        func.count(func.distinct(canonical)).label("breadth"),
                        func.count(UsageAnalytics.id).label("depth"),
                        func.count(UsageAnalytics.id)
                        .filter(canonical.in_(AI_FEATURE_KEYS))
                        .label("ai_feature_events"),
                    )
                    .select_from(UsageAnalytics)
                    .join(base_users, base_users.c.user_id == UsageAnalytics.user_id)
                    .where(
                        UsageAnalytics.created_at >= metric_start_at,
                        UsageAnalytics.created_at < metric_end_at,
                        canonical.is_not(None),
                        *event_filter,
                    )
                    .group_by(base_users.c.user_id)
                )
            ).all()
            for row in feature_rows:
                uid = str(row.user_id)
                breadth_by_user[uid] = int(row.breadth or 0)
                depth_by_user[uid] = int(row.depth or 0)
                ai_feature_by_user[uid] = int(row.ai_feature_events or 0)

            optimization_rows = (
                await db.execute(
                    select(
                        base_users.c.user_id,
                        func.count(Optimization.id).label("optimizations"),
                    )
                    .select_from(Optimization)
                    .join(base_users, base_users.c.user_id == Optimization.user_id)
                    .where(
                        Optimization.created_at >= metric_start_at,
                        Optimization.created_at < metric_end_at,
                    )
                    .group_by(base_users.c.user_id)
                )
            ).all()
            for row in optimization_rows:
                optimizations_by_user[str(row.user_id)] = int(row.optimizations or 0)

            export_condition = or_(
                func.lower(UsageAnalytics.action).like("%export%"),
                canonical == "exports",
            )
            export_rows = (
                await db.execute(
                    select(
                        base_users.c.user_id,
                        func.count(UsageAnalytics.id).label("exports"),
                    )
                    .select_from(UsageAnalytics)
                    .join(base_users, base_users.c.user_id == UsageAnalytics.user_id)
                    .where(
                        UsageAnalytics.created_at >= metric_start_at,
                        UsageAnalytics.created_at < metric_end_at,
                        export_condition,
                        *event_filter,
                    )
                    .group_by(base_users.c.user_id)
                )
            ).all()
            for row in export_rows:
                exports_by_user[str(row.user_id)] = int(row.exports or 0)

            # First core-value event (all available history up to now).
            core_usage_condition = or_(
                canonical.in_(CORE_FEATURE_KEYS),
                func.lower(UsageAnalytics.action).like("%export%"),
            )
            first_compile_rows = (
                await db.execute(
                    select(
                        base_users.c.user_id,
                        func.min(Compilation.created_at).label("first_at"),
                    )
                    .select_from(Compilation)
                    .join(base_users, base_users.c.user_id == Compilation.user_id)
                    .where(
                        Compilation.status == "completed",
                        Compilation.created_at <= now,
                    )
                    .group_by(base_users.c.user_id)
                )
            ).all()
            first_optimization_rows = (
                await db.execute(
                    select(
                        base_users.c.user_id,
                        func.min(Optimization.created_at).label("first_at"),
                    )
                    .select_from(Optimization)
                    .join(base_users, base_users.c.user_id == Optimization.user_id)
                    .where(Optimization.created_at <= now)
                    .group_by(base_users.c.user_id)
                )
            ).all()
            first_core_usage_rows = (
                await db.execute(
                    select(
                        base_users.c.user_id,
                        func.min(UsageAnalytics.created_at).label("first_at"),
                    )
                    .select_from(UsageAnalytics)
                    .join(base_users, base_users.c.user_id == UsageAnalytics.user_id)
                    .where(
                        UsageAnalytics.created_at <= now,
                        core_usage_condition,
                        *event_filter,
                    )
                    .group_by(base_users.c.user_id)
                )
            ).all()
            for rows in (
                first_compile_rows,
                first_optimization_rows,
                first_core_usage_rows,
            ):
                for row in rows:
                    first_at = _utc(row.first_at)
                    if first_at is None:
                        continue
                    uid = str(row.user_id)
                    current = first_core_by_user.get(uid)
                    if current is None or first_at < current:
                        first_core_by_user[uid] = first_at

            notes_rows = (
                await db.execute(
                    select(
                        base_users.c.user_id,
                        func.count(AdminUserNote.id).label("note_count"),
                    )
                    .select_from(AdminUserNote)
                    .join(
                        base_users,
                        base_users.c.user_id == AdminUserNote.target_user_id,
                    )
                    .where(
                        AdminUserNote.created_at >= metric_start_at,
                        AdminUserNote.created_at < metric_end_at,
                        AdminUserNote.deleted_at.is_(None),
                    )
                    .group_by(base_users.c.user_id)
                )
            ).all()
            for row in notes_rows:
                notes_by_user[str(row.user_id)] = int(row.note_count or 0)

            tags_rows = (
                await db.execute(
                    select(
                        base_users.c.user_id,
                        func.count(AdminUserTag.id).label("tag_count"),
                    )
                    .select_from(AdminUserTag)
                    .join(
                        base_users,
                        base_users.c.user_id == AdminUserTag.target_user_id,
                    )
                    .where(
                        AdminUserTag.created_at >= metric_start_at,
                        AdminUserTag.created_at < metric_end_at,
                        AdminUserTag.removed_at.is_(None),
                    )
                    .group_by(base_users.c.user_id)
                )
            ).all()
            for row in tags_rows:
                tags_by_user[str(row.user_id)] = int(row.tag_count or 0)

            refund_rows = (
                await db.execute(
                    select(
                        base_users.c.user_id,
                        func.count(AdminRefundRequest.id).label("refund_count"),
                    )
                    .select_from(AdminRefundRequest)
                    .join(Payment, Payment.id == AdminRefundRequest.payment_id)
                    .join(base_users, base_users.c.user_id == Payment.user_id)
                    .where(
                        AdminRefundRequest.requested_at >= metric_start_at,
                        AdminRefundRequest.requested_at < metric_end_at,
                        AdminRefundRequest.request_kind.in_(("refund", "goodwill")),
                    )
                    .group_by(base_users.c.user_id)
                )
            ).all()
            for row in refund_rows:
                refunds_by_user[str(row.user_id)] = int(row.refund_count or 0)

            support_action_condition = or_(
                AdminAuditLog.action.like("user.verification_email.send.%"),
                AdminAuditLog.action.like("user.password_reset.send.%"),
                AdminAuditLog.action.like("user.payment_receipt.send.%"),
                AdminAuditLog.action.like("user.support_action%"),
                AdminAuditLog.action.like("support.%"),
            )
            audit_rows = (
                await db.execute(
                    select(
                        base_users.c.user_id,
                        func.count(AdminAuditLog.id).label("action_count"),
                    )
                    .select_from(AdminAuditLog)
                    .join(
                        base_users,
                        cast(base_users.c.user_id, String) == AdminAuditLog.target_id,
                    )
                    .where(
                        AdminAuditLog.target_type == "user",
                        AdminAuditLog.created_at >= metric_start_at,
                        AdminAuditLog.created_at < metric_end_at,
                        support_action_condition,
                    )
                    .group_by(base_users.c.user_id)
                )
            ).all()
            for row in audit_rows:
                support_audit_by_user[str(row.user_id)] = int(row.action_count or 0)

        def _cohort_metrics(ids: list[str]) -> dict[str, Any]:
            n = len(ids)
            breadth_values = [breadth_by_user.get(uid, 0) for uid in ids]
            depth_values = [depth_by_user.get(uid, 0) for uid in ids]

            activated_days: list[float] = []
            within_7d_users = 0
            for uid in ids:
                first_at = first_core_by_user.get(uid)
                if first_at is None:
                    continue
                created_at = users[uid]["created_at"]
                delta_days = max(0.0, (first_at - created_at).total_seconds() / 86400.0)
                activated_days.append(delta_days)
                if delta_days <= 7.0:
                    within_7d_users += 1
            activated_users = len(activated_days)

            ai_users = [
                uid
                for uid in ids
                if optimizations_by_user.get(uid, 0) > 0
                or ai_feature_by_user.get(uid, 0) > 0
            ]
            export_users = [uid for uid in ids if exports_by_user.get(uid, 0) > 0]

            plan_counts = Counter(users[uid]["plan"] for uid in ids)
            plan_mix: list[dict[str, Any]] = []
            suppressed_plan_cells = 0
            for plan_key, count in sorted(
                plan_counts.items(), key=lambda item: (-item[1], item[0])
            ):
                if count < MIN_COHORT_SIZE:
                    suppressed_plan_cells += 1
                    plan_mix.append(
                        {
                            "plan": plan_key,
                            "label": _plan_label(plan_key),
                            "count": None,
                            "share_pct": None,
                            "suppressed": True,
                        }
                    )
                else:
                    plan_mix.append(
                        {
                            "plan": plan_key,
                            "label": _plan_label(plan_key),
                            "count": count,
                            "share_pct": _pct(count, n),
                            "suppressed": False,
                        }
                    )

            notes_users = [uid for uid in ids if notes_by_user.get(uid, 0) > 0]
            tags_users = [uid for uid in ids if tags_by_user.get(uid, 0) > 0]
            refund_users = [uid for uid in ids if refunds_by_user.get(uid, 0) > 0]
            audit_users = [uid for uid in ids if support_audit_by_user.get(uid, 0) > 0]
            any_support_users = set(notes_users) | set(tags_users) | set(refund_users) | set(audit_users)

            return {
                "cohort_size": n,
                "feature_breadth": {
                    "mean": _mean(breadth_values),
                    "median": _median(breadth_values),
                },
                "feature_depth": {
                    "mean": _mean(depth_values),
                    "median": _median(depth_values),
                },
                "activation": {
                    "core_value_definition": (
                        "Completion of a compilation, optimization, or a core feature/export event "
                        "(compile, llm_optimize, exports)."
                    ),
                    "activated_users": activated_users,
                    "median_days_signup_to_first_core_value": _median(activated_days),
                    "within_7d_users": within_7d_users,
                    "within_7d_rate_pct": _pct(within_7d_users, n),
                    "within_7d_ci_95_pct": _ci_pct(within_7d_users, n),
                    "within_7d_among_activated_pct": _pct(
                        within_7d_users, activated_users
                    ),
                },
                "ai_usage": {
                    "users": len(ai_users),
                    "rate_pct": _pct(len(ai_users), n),
                    "ci_95_pct": _ci_pct(len(ai_users), n),
                    "optimizations": sum(
                        optimizations_by_user.get(uid, 0) for uid in ids
                    ),
                    "feature_events": sum(ai_feature_by_user.get(uid, 0) for uid in ids),
                },
                "exports": {
                    "users": len(export_users),
                    "events": sum(exports_by_user.get(uid, 0) for uid in ids),
                    "rate_pct": _pct(len(export_users), n),
                    "ci_95_pct": _ci_pct(len(export_users), n),
                },
                "plan_mix": plan_mix,
                "suppressed_plan_cells": suppressed_plan_cells,
                "support_signals": {
                    "users_with_any_signal": len(any_support_users),
                    "rate_pct": _pct(len(any_support_users), n),
                    "ci_95_pct": _ci_pct(len(any_support_users), n),
                    "admin_notes": {
                        "users": len(notes_users),
                        "count": sum(notes_by_user.get(uid, 0) for uid in ids),
                    },
                    "admin_tags": {
                        "users": len(tags_users),
                        "count": sum(tags_by_user.get(uid, 0) for uid in ids),
                    },
                    "refund_goodwill_requests": {
                        "users": len(refund_users),
                        "count": sum(refunds_by_user.get(uid, 0) for uid in ids),
                    },
                    "support_audit_actions": {
                        "users": len(audit_users),
                        "count": sum(
                            support_audit_by_user.get(uid, 0) for uid in ids
                        ),
                    },
                },
            }

        cohorts_payload: dict[str, dict[str, Any]] = {}
        cohort_metrics: dict[str, dict[str, Any] | None] = {}
        for key in COHORT_KEYS:
            ids = cohort_ids[key]
            if not visible[key]:
                cohorts_payload[key] = {
                    "key": key,
                    "label": COHORT_LABELS[key],
                    "suppressed": True,
                    "visible": False,
                    "count": None,
                    "metrics": None,
                }
                cohort_metrics[key] = None
                continue
            metrics = _cohort_metrics(ids)
            cohort_metrics[key] = metrics
            cohorts_payload[key] = {
                "key": key,
                "label": COHORT_LABELS[key],
                "suppressed": False,
                "visible": True,
                "count": len(ids),
                "metrics": metrics,
            }

        comparison_rows: list[dict[str, Any]] = []
        comparison_available = bool(visible["power"] and visible["churned"])
        if comparison_available:
            power_metrics = cohort_metrics["power"]
            churned_metrics = cohort_metrics["churned"]
            assert power_metrics is not None and churned_metrics is not None
            power_n = len(cohort_ids["power"])
            churned_n = len(cohort_ids["churned"])

            def _proportion_row(
                metric: str,
                label: str,
                power_successes: int,
                churned_successes: int,
            ) -> dict[str, Any]:
                power_rate = _pct(power_successes, power_n)
                churned_rate = _pct(churned_successes, churned_n)
                difference = round(power_rate - churned_rate, 2)
                interval = newcombe_difference_interval(
                    power_successes,
                    power_n,
                    churned_successes,
                    churned_n,
                )
                return {
                    "metric": metric,
                    "label": label,
                    "kind": "proportion",
                    "power": power_rate,
                    "churned": churned_rate,
                    "difference_pp": difference,
                    "ci_95_pp": (
                        [round(interval[0] * 100, 2), round(interval[1] * 100, 2)]
                        if interval is not None
                        else None
                    ),
                    "ci_method": "newcombe_95",
                    "inference": "observational_descriptive",
                }

            comparison_rows.extend(
                [
                    _proportion_row(
                        "activation_within_7d_rate_pct",
                        "First core value within 7 days",
                        power_metrics["activation"]["within_7d_users"],
                        churned_metrics["activation"]["within_7d_users"],
                    ),
                    _proportion_row(
                        "ai_usage_rate_pct",
                        "AI usage rate",
                        power_metrics["ai_usage"]["users"],
                        churned_metrics["ai_usage"]["users"],
                    ),
                    _proportion_row(
                        "export_rate_pct",
                        "Export rate",
                        power_metrics["exports"]["users"],
                        churned_metrics["exports"]["users"],
                    ),
                    _proportion_row(
                        "support_signal_rate_pct",
                        "Any first-party support signal",
                        power_metrics["support_signals"]["users_with_any_signal"],
                        churned_metrics["support_signals"]["users_with_any_signal"],
                    ),
                ]
            )
            for metric, label, power_value, churned_value in (
                (
                    "feature_breadth_mean",
                    "Feature breadth (mean)",
                    power_metrics["feature_breadth"]["mean"],
                    churned_metrics["feature_breadth"]["mean"],
                ),
                (
                    "feature_breadth_median",
                    "Feature breadth (median)",
                    power_metrics["feature_breadth"]["median"],
                    churned_metrics["feature_breadth"]["median"],
                ),
                (
                    "feature_depth_mean",
                    "Feature depth (mean)",
                    power_metrics["feature_depth"]["mean"],
                    churned_metrics["feature_depth"]["mean"],
                ),
                (
                    "feature_depth_median",
                    "Feature depth (median)",
                    power_metrics["feature_depth"]["median"],
                    churned_metrics["feature_depth"]["median"],
                ),
                (
                    "median_days_signup_to_first_core_value",
                    "Median days to first core value",
                    power_metrics["activation"]["median_days_signup_to_first_core_value"],
                    churned_metrics["activation"]["median_days_signup_to_first_core_value"],
                ),
            ):
                difference = (
                    round(float(power_value) - float(churned_value), 2)
                    if power_value is not None and churned_value is not None
                    else None
                )
                comparison_rows.append(
                    {
                        "metric": metric,
                        "label": label,
                        "kind": "continuous",
                        "power": power_value,
                        "churned": churned_value,
                        "difference": difference,
                        "ci_95": None,
                        "ci_method": None,
                        "inference": "descriptive_only",
                    }
                )

        suppressed_cohorts = sum(1 for key in COHORT_KEYS if not visible[key])
        return {
            "definition_version": DEFINITION_VERSION,
            "days": metric_days,
            "start_date": start_day.isoformat(),
            "end_date": end_day.isoformat(),
            "timezone": "UTC",
            "metric_window": {
                "days": metric_days,
                "start_date": start_day.isoformat(),
                "end_date": end_day.isoformat(),
                "start": metric_start_at.isoformat(),
                "end": metric_end_at.isoformat(),
                "timezone": "UTC",
            },
            "filters": {
                "days": metric_days,
                "plan": selected_plans or None,
                "include_internal": bool(include_internal),
                "timezone": "UTC",
            },
            "cohort": await cohort_context(db, include_internal=include_internal),
            "minimum_cohort_size": MIN_COHORT_SIZE,
            "suppressed": suppressed_cohorts > 0,
            "suppressed_cohorts": suppressed_cohorts,
            "windows": {
                "qualification_lookback_days": POWER_LOOKBACK_DAYS,
                "power_min_active_weeks": POWER_MIN_ACTIVE_WEEKS,
                "power_min_distinct_features": POWER_MIN_FEATURES,
                "churn_paid_cancellation_lookback_days": CHURN_PAID_CANCELLATION_LOOKBACK_DAYS,
                "churn_inactivity_days": CHURN_INACTIVITY_DAYS,
                "metric_window_days": metric_days,
                "classification_window_fixed": True,
            },
            "definitions": _definitions(metric_days),
            "cohorts": cohorts_payload,
            "comparison": {
                "available": comparison_available,
                "suppressed": not comparison_available,
                "ci_method": "newcombe_95" if comparison_available else None,
                "continuous_inference": "descriptive_only",
                "rows": comparison_rows if comparison_available else [],
            },
            "caveats": [
                "Observational and correlational only; no causal claims.",
                "Cohort classification uses fixed trailing lookbacks (84d/90d/30d); days only changes the metric window.",
                "Cohorts below 5 accounts are suppressed entirely; plan cells below 5 accounts have suppressed counts.",
                "First-party support signals include aggregate metadata only, never note bodies or email content.",
                "Continuous metrics are descriptive only; confidence intervals are reported only for proportions when both cohorts are visible.",
            ],
            "generated_at": now.isoformat(),
        }


admin_power_churn_service = AdminPowerChurnService()


async def snapshot(
    db: AsyncSession,
    *,
    days: int = 30,
    plan: str | None = None,
    include_internal: bool = False,
) -> dict[str, Any]:
    """Module-level alias for ``admin_power_churn_service.snapshot``."""
    return await admin_power_churn_service.snapshot(
        db,
        days=days,
        plan=plan,
        include_internal=include_internal,
    )
