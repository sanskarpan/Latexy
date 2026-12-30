"""
Analytics Service for tracking user behavior and system metrics.
"""

import asyncio
import inspect
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence
from uuid import UUID

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import resolve_plan_family
from ..core.log_sanitize import sanitize_for_log
from ..core.logging import get_logger
from ..core.redis import cache_manager, redis_manager
from ..core.telemetry_metadata import redact_metadata
from ..database.models import (
    BillingWebhookEvent,
    Compilation,
    DeviceTrial,
    Optimization,
    Payment,
    PaymentRefund,
    Subscription,
    TrialAttribution,
    UsageAnalytics,
    User,
)
from .admin_revenue_service import chargeback_totals
from .analytics_definitions import (
    MRR_SUBSCRIPTION_STATUSES,
    PAID_CONVERSION_PAYMENT_STATUSES,
    REVENUE_PAYMENT_STATUSES,
    SETTLED_PAYMENT_STATUSES,
    cohort_context,
    exclude_internal_event,
    exclude_internal_trial,
    exclude_internal_user,
    payment_status_summary,
    previous_utc_day_window,
    refund_filters,
    utc_day_window,
)
from .client_environment import normalize_country_code
from .landing_conversion_service import (
    normalize_device_class,
    normalize_experiment,
    normalize_page_key,
    normalize_variant,
)
from .localization_analytics_service import normalize_ui_locale
from .path_analysis_service import sanitize_path_route
from .posthog_service import posthog_service
from .signup_funnel_service import signup_funnel_service

logger = get_logger(__name__)

class AnalyticsService:
    """Service for collecting and analyzing usage data."""

    def __init__(self):
        self.redis_key_prefix = "analytics:"

    async def track_event(
        self,
        db: AsyncSession,
        event_type: str,
        user_id: Optional[UUID] = None,
        device_fingerprint: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        is_test_account: Optional[bool] = None,
        resource_type: Optional[str] = None,
    ) -> bool:
        """Track a user event for analytics."""
        try:
            resolved_test = await self._resolve_test_event_flag(
                db, user_id, is_test_account
            )
            event_metadata = dict(metadata or {})
            if resolved_test:
                # Propagate the cohort flag to the first-party row (column) and
                # to the PostHog mirror (bounded boolean property) so internal
                # traffic can be filtered downstream without a join.
                event_metadata["is_test_account"] = True
            resolved_resource_type = (
                resource_type
                if resource_type is not None
                else (metadata.get('resource_type') if metadata else None)
            )
            analytics_record = UsageAnalytics(
                user_id=user_id,
                device_fingerprint=device_fingerprint,
                action=event_type,
                resource_type=resolved_resource_type,
                event_metadata=event_metadata,
                ip_address=ip_address,
                user_agent=user_agent,
                is_test_event=resolved_test,
            )

            added = db.add(analytics_record)
            # Real AsyncSession.add is synchronous. A few route-policy tests use
            # an AsyncMock session; awaiting the returned coroutine keeps those
            # harnesses warning-free without changing production behavior.
            if inspect.isawaitable(added):
                await added
            await db.commit()

            # Also cache in Redis for real-time analytics
            await self._cache_event(event_type, user_id, device_fingerprint, metadata)

            # Mirror the same first-party event into PostHog. The service drops
            # direct identifiers and is a no-op when no key is configured.
            posthog_service.capture_event(
                user_id=str(user_id) if user_id else None,
                event_type=event_type,
                metadata=event_metadata,
            )

            logger.info(f"Tracked event: {sanitize_for_log(event_type)} for user: {sanitize_for_log(user_id)}")
            return True

        except Exception as e:
            logger.error("Error tracking event %s (%s)", sanitize_for_log(event_type), type(e).__name__)
            await db.rollback()
            return False

    @staticmethod
    async def _resolve_test_event_flag(
        db: AsyncSession,
        user_id: Optional[UUID],
        explicit: Optional[bool],
    ) -> bool:
        """Resolve the event's cohort flag from the explicit account flag.

        A caller that already knows the cohort (compile admission, tests) can
        pass it directly. Otherwise one indexed lookup reads the authoritative
        ``users.is_test_account`` value. A mocked/absent session leaves the
        event in the live cohort rather than guessing.
        """
        if explicit is not None:
            return bool(explicit)
        if not user_id:
            return False
        try:
            row = await db.execute(
                select(User.is_test_account).where(User.id == user_id).limit(1)
            )
            return row.scalar_one_or_none() is True
        except Exception:
            return False

    async def track_event_in_own_session(
        self,
        *,
        event_type: str,
        user_id: Optional[UUID],
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Record a milestone after the response, using a separate session.

        FastAPI runs this as a background task, so a download/create response
        never waits for analytics or shares its transaction.
        """
        if not user_id:
            return
        try:
            from ..database.connection import get_async_db_session

            async with get_async_db_session() as background_db:
                await asyncio.wait_for(
                    self.track_event(
                        background_db,
                        event_type=event_type,
                        user_id=user_id,
                        metadata=metadata,
                    ),
                    timeout=5,
                )
        except Exception as exc:
            logger.warning(
                "Background analytics milestone failed (%s)",
                type(exc).__name__,
            )

    async def _cache_event(
        self,
        event_type: str,
        user_id: Optional[UUID],
        device_fingerprint: Optional[str],
        metadata: Optional[Dict[str, Any]]
    ):
        """Cache event in Redis for real-time analytics."""
        try:
            if not redis_manager.redis_client:
                return

            # Daily event counter
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            daily_key = f"{self.redis_key_prefix}daily:{today}:{event_type}"
            await redis_manager.redis_client.incr(daily_key)
            await redis_manager.redis_client.expire(daily_key, 86400 * 7)  # 7 days

            # Hourly event counter
            hour = datetime.now(timezone.utc).strftime("%Y-%m-%d:%H")
            hourly_key = f"{self.redis_key_prefix}hourly:{hour}:{event_type}"
            await redis_manager.redis_client.incr(hourly_key)
            await redis_manager.redis_client.expire(hourly_key, 86400)  # 24 hours

            # User-specific events (if user is logged in)
            if user_id:
                user_key = f"{self.redis_key_prefix}user:{user_id}:{event_type}"
                await redis_manager.redis_client.incr(user_key)
                await redis_manager.redis_client.expire(user_key, 86400 * 30)  # 30 days

        except Exception as e:
            logger.error("Error caching event (%s)", type(e).__name__)

    async def get_user_analytics(
        self,
        db: AsyncSession,
        user_id: UUID,
        days: int = 30
    ) -> Dict[str, Any]:
        """Get analytics data for a specific user."""
        try:
            # PERF-003: cache-aside — return cached result if available
            cache_key = f"analytics:user:{user_id}:{days}"
            try:
                cached = await cache_manager.get(cache_key)
                if cached is not None:
                    return cached
            except Exception:
                pass  # Redis unavailable — fall through to DB

            _start_day, _end_day, start_date, end_date, period_days = utc_day_window(
                days
            )

            # PERF-001: SQL aggregations instead of fetching all rows into Python
            # Compilation counts and timing via a single SQL query
            comp_agg_query = select(
                func.count(Compilation.id).label("total"),
                func.count(Compilation.id).filter(Compilation.status == "completed").label("completed"),
                func.avg(Compilation.compilation_time).label("avg_time"),
            ).where(
                and_(
                    Compilation.user_id == user_id,
                    Compilation.created_at >= start_date,
                )
            )
            comp_agg_row = (await db.execute(comp_agg_query)).one()
            total_compilations = comp_agg_row.total or 0
            successful_compilations = comp_agg_row.completed or 0
            avg_compilation_time = float(comp_agg_row.avg_time or 0)

            # Optimization count via a single SQL query
            opt_count_query = select(func.count(Optimization.id)).where(
                and_(
                    Optimization.user_id == user_id,
                    Optimization.created_at >= start_date,
                )
            )
            total_optimizations = (await db.execute(opt_count_query)).scalar() or 0

            # Feature usage: aggregate by action in SQL
            feature_usage_query = select(
                UsageAnalytics.action,
                func.count(UsageAnalytics.id).label("cnt"),
            ).where(
                and_(
                    UsageAnalytics.user_id == user_id,
                    UsageAnalytics.created_at >= start_date,
                )
            ).group_by(UsageAnalytics.action)
            feature_usage_rows = (await db.execute(feature_usage_query)).all()
            feature_usage = {row.action: row.cnt for row in feature_usage_rows if row.action}

            # Daily activity: aggregate by date in SQL using date_trunc.
            # The labelled expression is built once and reused in GROUP BY —
            # two separate func.date_trunc() calls compile to distinct bind
            # params, which Postgres rejects as an ungrouped column.
            day_bucket = func.date_trunc("day", UsageAnalytics.created_at).label("day")
            daily_agg_query = select(
                day_bucket,
                func.count(UsageAnalytics.id).label("cnt"),
            ).where(
                and_(
                    UsageAnalytics.user_id == user_id,
                    UsageAnalytics.created_at >= start_date,
                )
            ).group_by(day_bucket)
            daily_rows = (await db.execute(daily_agg_query)).all()
            daily_activity = {
                row.day.strftime("%Y-%m-%d"): row.cnt
                for row in daily_rows
                if row.day is not None
            }

            result = {
                "user_id": str(user_id),
                "period_days": period_days,
                "total_compilations": total_compilations,
                "successful_compilations": successful_compilations,
                "success_rate": (successful_compilations / total_compilations * 100) if total_compilations > 0 else 0,
                "total_optimizations": total_optimizations,
                "avg_compilation_time": round(avg_compilation_time, 2),
                "feature_usage": feature_usage,
                "daily_activity": daily_activity,
                "most_active_day": max(daily_activity, key=daily_activity.get) if daily_activity else None,
            }

            # PERF-003: store in cache for 5 minutes
            try:
                await cache_manager.set(cache_key, result, ttl=300)
            except Exception:
                pass  # Redis unavailable — best effort

            return result

        except Exception as e:
            # Do NOT mask infra failures as "no data" — let the route return 500
            # rather than a misleading empty/404 result.
            logger.error("Error getting user analytics (%s)", type(e).__name__)
            raise

    async def get_user_analytics_timeseries(
        self,
        db: AsyncSession,
        user_id: UUID,
        days: int = 30
    ) -> Dict[str, Any]:
        """Get richer per-day analytics for a specific user."""
        try:
            period_days = max(1, min(days, 365))
            today = datetime.now(timezone.utc).date()
            start_day = today - timedelta(days=period_days - 1)
            start_date = datetime.combine(start_day, datetime.min.time(), tzinfo=timezone.utc)

            compilations_query = select(Compilation).where(
                and_(
                    Compilation.user_id == user_id,
                    Compilation.created_at >= start_date
                )
            )
            compilations = (await db.execute(compilations_query)).scalars().all()

            optimizations_query = select(Optimization).where(
                and_(
                    Optimization.user_id == user_id,
                    Optimization.created_at >= start_date
                )
            )
            optimizations = (await db.execute(optimizations_query)).scalars().all()

            events_query = select(UsageAnalytics).where(
                and_(
                    UsageAnalytics.user_id == user_id,
                    UsageAnalytics.created_at >= start_date
                )
            )
            events = (await db.execute(events_query)).scalars().all()

            days_list = [
                (start_day + timedelta(days=i)).strftime("%Y-%m-%d")
                for i in range(period_days)
            ]

            activity_map: Dict[str, Dict[str, int]] = {
                day: {
                    "events": 0,
                    "compile_events": 0,
                    "optimize_events": 0,
                    "feature_events": 0,
                }
                for day in days_list
            }
            compilation_map: Dict[str, Dict[str, Any]] = {
                day: {
                    "total": 0,
                    "completed": 0,
                    "failed": 0,
                    "cancelled": 0,
                    "latency_sum": 0.0,
                    "latency_count": 0,
                }
                for day in days_list
            }
            optimization_map: Dict[str, Dict[str, Any]] = {
                day: {
                    "total": 0,
                    "tokens_sum": 0,
                    "tokens_count": 0,
                    "ats_sum": 0.0,
                    "ats_count": 0,
                }
                for day in days_list
            }
            feature_totals: Dict[str, int] = {}
            feature_last_used: Dict[str, datetime] = {}

            for event in events:
                day = event.created_at.strftime("%Y-%m-%d")
                if day not in activity_map:
                    continue
                activity_map[day]["events"] += 1

                action = event.action or ""
                if action in {"compile", "latex_compilation"}:
                    activity_map[day]["compile_events"] += 1
                if action in {"optimize", "combined", "llm_optimization"}:
                    activity_map[day]["optimize_events"] += 1

                feature_key = None
                metadata = event.event_metadata or {}
                if isinstance(metadata, dict) and metadata.get("feature"):
                    feature_key = str(metadata["feature"])
                elif action:
                    feature_key = action

                if feature_key:
                    activity_map[day]["feature_events"] += 1
                    feature_totals[feature_key] = feature_totals.get(feature_key, 0) + 1
                    previous = feature_last_used.get(feature_key)
                    if previous is None or event.created_at > previous:
                        feature_last_used[feature_key] = event.created_at

            for item in compilations:
                day = item.created_at.strftime("%Y-%m-%d")
                if day not in compilation_map:
                    continue
                entry = compilation_map[day]
                entry["total"] += 1
                status = (item.status or "").lower()
                if status == "completed":
                    entry["completed"] += 1
                elif status == "failed":
                    entry["failed"] += 1
                elif status == "cancelled":
                    entry["cancelled"] += 1

                if item.compilation_time is not None:
                    entry["latency_sum"] += float(item.compilation_time)
                    entry["latency_count"] += 1

            for item in optimizations:
                day = item.created_at.strftime("%Y-%m-%d")
                if day not in optimization_map:
                    continue
                entry = optimization_map[day]
                entry["total"] += 1

                if item.tokens_used is not None:
                    entry["tokens_sum"] += int(item.tokens_used)
                    entry["tokens_count"] += 1

                ats_score_value = None
                if isinstance(item.ats_score, dict):
                    if isinstance(item.ats_score.get("overall_score"), (int, float)):
                        ats_score_value = float(item.ats_score["overall_score"])
                    elif isinstance(item.ats_score.get("overall"), (int, float)):
                        ats_score_value = float(item.ats_score["overall"])
                elif isinstance(item.ats_score, (int, float)):
                    ats_score_value = float(item.ats_score)

                if ats_score_value is not None:
                    entry["ats_sum"] += ats_score_value
                    entry["ats_count"] += 1

            activity_series = [
                {
                    "date": day,
                    "events": activity_map[day]["events"],
                    "compile_events": activity_map[day]["compile_events"],
                    "optimize_events": activity_map[day]["optimize_events"],
                    "feature_events": activity_map[day]["feature_events"],
                }
                for day in days_list
            ]
            compilation_series = [
                {
                    "date": day,
                    "total": compilation_map[day]["total"],
                    "completed": compilation_map[day]["completed"],
                    "failed": compilation_map[day]["failed"],
                    "cancelled": compilation_map[day]["cancelled"],
                    "avg_latency": round(
                        compilation_map[day]["latency_sum"] / compilation_map[day]["latency_count"],
                        2
                    ) if compilation_map[day]["latency_count"] > 0 else 0,
                }
                for day in days_list
            ]
            optimization_series = [
                {
                    "date": day,
                    "total": optimization_map[day]["total"],
                    "avg_tokens": round(
                        optimization_map[day]["tokens_sum"] / optimization_map[day]["tokens_count"],
                        2
                    ) if optimization_map[day]["tokens_count"] > 0 else 0,
                    "avg_ats_score": round(
                        optimization_map[day]["ats_sum"] / optimization_map[day]["ats_count"],
                        2
                    ) if optimization_map[day]["ats_count"] > 0 else 0,
                }
                for day in days_list
            ]
            feature_series = sorted(
                [
                    {
                        "feature": feature,
                        "count": count,
                        "last_used_at": feature_last_used[feature].isoformat() if feature in feature_last_used else None,
                    }
                    for feature, count in feature_totals.items()
                ],
                key=lambda item: item["count"],
                reverse=True,
            )

            status_distribution = {
                "completed": sum(1 for c in compilations if (c.status or "").lower() == "completed"),
                "processing": sum(1 for c in compilations if (c.status or "").lower() == "processing"),
                "queued": sum(1 for c in compilations if (c.status or "").lower() == "queued"),
                "failed": sum(1 for c in compilations if (c.status or "").lower() == "failed"),
                "cancelled": sum(1 for c in compilations if (c.status or "").lower() == "cancelled"),
            }

            return {
                "user_id": str(user_id),
                "period_days": period_days,
                "activity_series": activity_series,
                "compilation_series": compilation_series,
                "optimization_series": optimization_series,
                "feature_series": feature_series,
                "status_distribution": status_distribution,
            }

        except Exception as e:
            logger.error("Error getting user analytics timeseries (%s)", type(e).__name__)
            return {}

    async def _trial_conversion_counts(
        self,
        db: AsyncSession,
        *,
        start: datetime,
        end: datetime,
        include_internal: bool,
    ) -> tuple[int, int]:
        """Return ``(converted_trials, eligible_trials)`` for a UTC window.

        A trial is eligible when it started inside the window. It is converted
        when its consent-gated attribution row records a paid timestamp. The
        numerator is always a subset of the denominator, so the headline trial
        conversion can never exceed 100%.
        """
        trial_filters = [
            DeviceTrial.created_at >= start,
            DeviceTrial.created_at < end,
        ]
        internal_filter = exclude_internal_trial(include_internal=include_internal)
        if internal_filter is not None:
            trial_filters.append(internal_filter)
        eligible = int(
            (
                await db.execute(
                    select(func.count(DeviceTrial.id)).where(*trial_filters)
                )
            ).scalar()
            or 0
        )
        converted = int(
            (
                await db.execute(
                    select(func.count(DeviceTrial.id))
                    .join(
                        TrialAttribution,
                        TrialAttribution.trial_id == DeviceTrial.id,
                    )
                    .where(*trial_filters, TrialAttribution.paid_at.is_not(None))
                )
            ).scalar()
            or 0
        )
        return min(converted, eligible), eligible

    @staticmethod
    def _trial_conversion_rate(converted: int, eligible: int) -> float:
        return round((converted / eligible) * 100, 2) if eligible else 0.0

    async def _paid_conversion_summary(
        self,
        db: AsyncSession,
        *,
        start: datetime,
        end: datetime,
        include_internal: bool,
    ) -> dict[str, Any]:
        """Paid conversion and comped-subscription counts on one definition.

        Paid means at least one settled payment in the window. A subscription
        in a paid state with no settled payment is labelled ``comped`` and is
        never counted as a conversion.
        """
        paid_filters = [
            Payment.created_at >= start,
            Payment.created_at < end,
            Payment.status.in_(PAID_CONVERSION_PAYMENT_STATUSES),
        ]
        internal_payment = exclude_internal_user(
            Payment.user_id, include_internal=include_internal
        )
        if internal_payment is not None:
            paid_filters.append(internal_payment)
        paid_conversions = int(
            (
                await db.execute(
                    select(func.count(func.distinct(Payment.user_id))).where(
                        *paid_filters
                    )
                )
            ).scalar()
            or 0
        )

        subscription_filters = [
            Subscription.status.in_(MRR_SUBSCRIPTION_STATUSES),
            or_(
                Subscription.current_period_end.is_(None),
                Subscription.current_period_end >= datetime.now(timezone.utc),
            ),
        ]
        internal_subscription = exclude_internal_user(
            Subscription.user_id, include_internal=include_internal
        )
        if internal_subscription is not None:
            subscription_filters.append(internal_subscription)
        subscription_rows = (
            await db.execute(
                select(Subscription.id, Subscription.user_id).where(
                    *subscription_filters
                )
            )
        ).all()
        payer_filters = [Payment.status.in_(SETTLED_PAYMENT_STATUSES)]
        internal_payer = exclude_internal_user(
            Payment.user_id, include_internal=include_internal
        )
        if internal_payer is not None:
            payer_filters.append(internal_payer)
        payer_ids = {
            str(value)
            for (value,) in (
                await db.execute(
                    select(func.distinct(Payment.user_id)).where(*payer_filters)
                )
            ).all()
            if value is not None
        }
        comped = sum(
            1 for _sid, user_id in subscription_rows if str(user_id) not in payer_ids
        )
        return {
            "paid_conversions": paid_conversions,
            "comped_subscriptions": comped,
            "active_subscriptions": len(subscription_rows),
        }

    async def get_system_analytics(
        self,
        db: AsyncSession,
        days: int = 7,
        *,
        include_internal: bool = False,
        now: datetime | None = None,
    ) -> Dict[str, Any]:
        """Get system-wide analytics.

        Every KPI excludes the explicit internal/test cohort by default. The
        response carries the cohort descriptor and a single paid/MRR definition
        block so the Analytics tab and the Revenue tab cannot disagree.

        ``days=N`` is ``N`` inclusive UTC calendar days ending today, the same
        window the daily rollup writes. ``now`` is an explicit test/operator
        seam; production callers omit it.
        """
        now = now or datetime.now(timezone.utc)
        try:
            start_day, end_day, start_date, end_date, period_days = utc_day_window(
                days, now=now
            )
            cohort = await cohort_context(db, include_internal=include_internal)
            user_filter = exclude_internal_user(
                User.id, include_internal=include_internal
            )
            compilation_filter = exclude_internal_user(
                Compilation.user_id, include_internal=include_internal
            )
            optimization_filter = exclude_internal_user(
                Optimization.user_id, include_internal=include_internal
            )

            def _with(conditions: list[Any], extra: Any) -> list[Any]:
                return conditions + ([extra] if extra is not None else [])

            # Total users
            total_users = int(
                (
                    await db.execute(
                        select(func.count(User.id)).where(
                            *_with([], user_filter)
                        )
                    )
                ).scalar()
                or 0
            )

            # New users in period
            new_users = int(
                (
                    await db.execute(
                        select(func.count(User.id)).where(
                            *_with(
                                [User.created_at >= start_date, User.created_at < end_date],
                                user_filter,
                            )
                        )
                    )
                ).scalar()
                or 0
            )

            # Total compilations
            total_compilations = int(
                (
                    await db.execute(
                        select(func.count(Compilation.id)).where(
                            *_with(
                                [
                                    Compilation.created_at >= start_date,
                                    Compilation.created_at < end_date,
                                ],
                                compilation_filter,
                            )
                        )
                    )
                ).scalar()
                or 0
            )

            # Successful compilations
            successful_compilations = int(
                (
                    await db.execute(
                        select(func.count(Compilation.id)).where(
                            *_with(
                                [
                                    Compilation.created_at >= start_date,
                                    Compilation.created_at < end_date,
                                    Compilation.status == "completed",
                                ],
                                compilation_filter,
                            )
                        )
                    )
                ).scalar()
                or 0
            )

            # Total optimizations
            total_optimizations = int(
                (
                    await db.execute(
                        select(func.count(Optimization.id)).where(
                            *_with(
                                [
                                    Optimization.created_at >= start_date,
                                    Optimization.created_at < end_date,
                                    Optimization.is_auto_save.is_not(True),
                                    Optimization.is_checkpoint.is_not(True),
                                ],
                                optimization_filter,
                            )
                        )
                    )
                ).scalar()
                or 0
            )

            # Active subscriptions share the Revenue tab's MRR definition:
            # active/cancel_scheduled, period open, billable (not comped).
            # ``_paid_conversion_summary`` computes the total and comp counts on
            # exactly the same filters.
            paid_summary = await self._paid_conversion_summary(
                db,
                start=start_date,
                end=end_date,
                include_internal=include_internal,
            )
            active_subscriptions = max(
                0,
                paid_summary["active_subscriptions"]
                - paid_summary["comped_subscriptions"],
            )

            # Revenue over the requested period (matches period_days in the response)
            revenue_query = select(func.sum(Payment.amount)).where(
                and_(
                    Payment.created_at >= start_date,
                    Payment.created_at < end_date,
                    Payment.currency == "INR",
                    Payment.status.in_(REVENUE_PAYMENT_STATUSES),
                )
            )
            revenue_filter = exclude_internal_user(
                Payment.user_id, include_internal=include_internal
            )
            if revenue_filter is not None:
                revenue_query = revenue_query.where(revenue_filter)
            total_revenue = int((await db.execute(revenue_query)).scalar() or 0)

            # Refunds follow the shared policy: the refund's own timestamp picks
            # the period, so a refund of an older payment lands here, not in the
            # historical payment month.
            refund_query = (
                select(func.sum(PaymentRefund.amount))
                .join(Payment, PaymentRefund.payment_id == Payment.id)
                .where(
                    *refund_filters(
                        start=start_date,
                        end=end_date,
                        currency="INR",
                    )
                )
            )
            refund_payment_filter = exclude_internal_user(
                Payment.user_id, include_internal=include_internal
            )
            if refund_payment_filter is not None:
                refund_query = refund_query.where(refund_payment_filter)
            total_revenue -= int((await db.execute(refund_query)).scalar() or 0)

            # Chargebacks and disputes use the Revenue tab's aggregate: one
            # latest event per provider resource linked to its local payment,
            # so a retried webhook cannot deduct the same dispute twice.
            chargebacks = await chargeback_totals(
                db,
                start=start_date,
                end=now,
                currency="INR",
                include_internal=include_internal,
            )
            total_chargebacks = int(chargebacks["total_minor"])
            total_revenue -= total_chargebacks

            # Trial conversions
            trial_users_query = select(func.count(DeviceTrial.id)).where(
                DeviceTrial.created_at >= start_date,
                DeviceTrial.created_at < end_date,
            )
            trial_filter = exclude_internal_trial(
                include_internal=include_internal
            )
            if trial_filter is not None:
                trial_users_query = trial_users_query.where(trial_filter)
            trial_users = int((await db.execute(trial_users_query)).scalar() or 0)

            converted_trials, eligible_trials = await self._trial_conversion_counts(
                db,
                start=start_date,
                end=end_date,
                include_internal=include_internal,
            )
            trial_conversion_rate = self._trial_conversion_rate(
                converted_trials, eligible_trials
            )

            # Get real-time metrics from first-party tables
            real_time_metrics = await self._get_real_time_metrics(
                db, include_internal=include_internal
            )

            return {
                "period_days": period_days,
                "window": {
                    "start": start_date.isoformat(),
                    "end": end_date.isoformat(),
                    "start_date": start_day.isoformat(),
                    "end_date": end_day.isoformat(),
                    "timezone": "UTC",
                    "definition": "inclusive UTC calendar days",
                },
                "total_users": total_users,
                "new_users": new_users,
                "total_compilations": total_compilations,
                "successful_compilations": successful_compilations,
                "success_rate": (successful_compilations / total_compilations * 100) if total_compilations > 0 else 0,
                "total_optimizations": total_optimizations,
                "active_subscriptions": active_subscriptions,
                "paid_conversions": paid_summary["paid_conversions"],
                "comped_subscriptions": paid_summary["comped_subscriptions"],
                "total_revenue_inr": total_revenue / 100,  # Convert from paise to rupees
                "chargebacks_inr": total_chargebacks / 100,
                "chargebacks_count": int(chargebacks["count"]),
                "trial_users": trial_users,
                "trial_conversions": converted_trials,
                "eligible_trials": eligible_trials,
                # Trial conversion is converted trials / eligible trials in the
                # same window; it cannot exceed 100% because the numerator is a
                # subset of the denominator.
                "conversion_rate": trial_conversion_rate,
                "trial_conversion_rate": trial_conversion_rate,
                "new_users_per_trial_device": (
                    round(new_users / trial_users, 4) if trial_users > 0 else 0.0
                ),
                "cohort": cohort,
                "definitions": {
                    **payment_status_summary(),
                    "paid_conversion": (
                        "distinct users with at least one settled payment "
                        "(paid/captured/succeeded/partially_refunded) in the period"
                    ),
                    "active_subscriptions": (
                        "subscriptions in active/cancel_scheduled whose current "
                        "period has not ended; past-due and comped rows are "
                        "reported separately"
                    ),
                    "trial_conversion": (
                        "converted trials / eligible trials; a converted trial has "
                        "a paid attribution timestamp, and both sides use the same "
                        "period and cohort filter"
                    ),
                    "chargebacks": (
                        "dispute/chargeback webhook events deduplicated by provider "
                        "resource and linked to the local payment; the full linked "
                        "payment amount is deducted from net revenue exactly once"
                    ),
                },
                "real_time_metrics": real_time_metrics,
            }

        except Exception as e:
            # Surface infra failures instead of returning {} (which would 500 via
            # Pydantic validation with no diagnostic).
            logger.error("Error getting system analytics (%s)", type(e).__name__)
            raise

    async def _get_real_time_metrics(
        self, db: AsyncSession, *, include_internal: bool = False
    ) -> Dict[str, Any]:
        """Return today/this-hour counters computed from first-party tables.

        Redis counters were never written on the production path, so the old
        implementation reported zeros while the database had activity. These
        are authoritative SQL counts; the response shape is unchanged.
        """
        try:
            now = datetime.now(timezone.utc)
            day_start = datetime.combine(now.date(), time.min, tzinfo=timezone.utc)
            hour_start = now.replace(minute=0, second=0, microsecond=0)
            next_day = day_start + timedelta(days=1)

            compilation_filter = exclude_internal_user(
                Compilation.user_id, include_internal=include_internal
            )
            optimization_filter = exclude_internal_user(
                Optimization.user_id, include_internal=include_internal
            )
            user_filter = exclude_internal_user(
                User.id, include_internal=include_internal
            )
            event_filter = exclude_internal_event(
                include_internal=include_internal
            )

            def _where(*conditions):
                return [condition for condition in conditions if condition is not None]

            async def _counts(start: datetime, end: datetime) -> dict[str, int]:
                compilations = int(
                    (
                        await db.execute(
                            select(func.count(Compilation.id)).where(
                                *_where(
                                    Compilation.created_at >= start,
                                    Compilation.created_at < end,
                                    compilation_filter,
                                )
                            )
                        )
                    ).scalar()
                    or 0
                )
                optimizations = int(
                    (
                        await db.execute(
                            select(func.count(Optimization.id)).where(
                                *_where(
                                    Optimization.created_at >= start,
                                    Optimization.created_at < end,
                                    Optimization.is_auto_save.is_not(True),
                                    Optimization.is_checkpoint.is_not(True),
                                    optimization_filter,
                                )
                            )
                        )
                    ).scalar()
                    or 0
                )
                registrations = int(
                    (
                        await db.execute(
                            select(func.count(User.id)).where(
                                *_where(
                                    User.created_at >= start,
                                    User.created_at < end,
                                    user_filter,
                                )
                            )
                        )
                    ).scalar()
                    or 0
                )
                logins = int(
                    (
                        await db.execute(
                            select(func.count(UsageAnalytics.id)).where(
                                *_where(
                                    UsageAnalytics.created_at >= start,
                                    UsageAnalytics.created_at < end,
                                    UsageAnalytics.action.in_(
                                        ("login", "user_login")
                                    ),
                                    event_filter,
                                )
                            )
                        )
                    ).scalar()
                    or 0
                )
                return {
                    "compilations": compilations,
                    "optimizations": optimizations,
                    "registrations": registrations,
                    "logins": logins,
                }

            return {
                "today": await _counts(day_start, next_day),
                "this_hour": await _counts(hour_start, now),
            }

        except Exception as e:
            logger.error("Error getting real-time metrics (%s)", type(e).__name__)
            return {}

    async def get_conversion_funnel(
        self,
        db: AsyncSession,
        days: int = 30,
        *,
        include_internal: bool = False,
        now: datetime | None = None,
    ) -> Dict[str, Any]:
        """Get conversion funnel analytics.

        The final step is paid conversions on the shared settled-payment
        definition, not a subscription status. The internal/test cohort is
        excluded by default and the same predicate is used for every step.
        ``days=N`` is the shared inclusive UTC calendar-day window.
        """
        try:
            # PERF-003: cache-aside
            window_day = (now or datetime.now(timezone.utc)).date().isoformat()
            cache_key = (
                f"analytics:funnel:{days}:{int(bool(include_internal))}:{window_day}"
            )
            try:
                cached = await cache_manager.get(cache_key)
                if cached is not None:
                    return cached
            except Exception:
                pass  # Redis unavailable — fall through to DB

            start_day, end_day, start_date, end_date, period_days = utc_day_window(
                days, now=now
            )
            cohort = await cohort_context(db, include_internal=include_internal)

            # PERF-002: replace Python-side JSON filter with SQL JSON path operator
            # .as_string() generates the ->> operator (text extraction, no JSON quoting)
            landing_conditions = [
                UsageAnalytics.action == "page_view",
                UsageAnalytics.created_at >= start_date,
                UsageAnalytics.created_at < end_date,
                UsageAnalytics.event_metadata["page"].as_string() == "landing",
            ]
            event_filter = exclude_internal_event(include_internal=include_internal)
            if event_filter is not None:
                landing_conditions.append(event_filter)
            landing_visits = int(
                (
                    await db.execute(
                        select(func.count(UsageAnalytics.id)).where(*landing_conditions)
                    )
                ).scalar()
                or 0
            )

            # Trial starts
            trial_conditions = [
                DeviceTrial.created_at >= start_date,
                DeviceTrial.created_at < end_date,
            ]
            trial_filter = exclude_internal_trial(
                include_internal=include_internal
            )
            if trial_filter is not None:
                trial_conditions.append(trial_filter)
            trial_starts = int(
                (
                    await db.execute(
                        select(func.count(DeviceTrial.id)).where(*trial_conditions)
                    )
                ).scalar()
                or 0
            )

            # Registrations
            user_filter = exclude_internal_user(
                User.id, include_internal=include_internal
            )
            registration_conditions = [
                User.created_at >= start_date,
                User.created_at < end_date,
            ]
            if user_filter is not None:
                registration_conditions.append(user_filter)
            registrations = int(
                (
                    await db.execute(
                        select(func.count(User.id)).where(*registration_conditions)
                    )
                ).scalar()
                or 0
            )

            # Paid conversions: distinct users with a settled payment in period.
            paid_conditions = [
                Payment.created_at >= start_date,
                Payment.created_at < end_date,
                Payment.status.in_(PAID_CONVERSION_PAYMENT_STATUSES),
            ]
            paid_filter = exclude_internal_user(
                Payment.user_id, include_internal=include_internal
            )
            if paid_filter is not None:
                paid_conditions.append(paid_filter)
            subscriptions = int(
                (
                    await db.execute(
                        select(func.count(func.distinct(Payment.user_id))).where(
                            *paid_conditions
                        )
                    )
                ).scalar()
                or 0
            )
            paid_summary = await self._paid_conversion_summary(
                db,
                start=start_date,
                end=end_date,
                include_internal=include_internal,
            )

            # Provider-segmented signup start -> complete -> verified funnel.
            # Always server-derived; anonymous attempt counters never assign an
            # account's provider.
            signup_funnel = await signup_funnel_service.signup_funnel(
                db,
                days=period_days,
                include_internal=include_internal,
                now=now,
            )

            # Calculate conversion rates
            # These are bounded period-count ratios, not cohort conversions.
            # Distinct paid users plus a visible cap avoid impossible >100%
            # funnel steps when the two sides cover different cohorts.
            trial_conversion = min((trial_starts / landing_visits * 100), 100.0) if landing_visits > 0 else 0
            registration_conversion = min((registrations / trial_starts * 100), 100.0) if trial_starts > 0 else 0
            subscription_conversion = min((subscriptions / registrations * 100), 100.0) if registrations > 0 else 0
            overall_conversion = min((subscriptions / landing_visits * 100), 100.0) if landing_visits > 0 else 0

            funnel_result = {
                "period_days": period_days,
                "window": {
                    "start": start_date.isoformat(),
                    "end": end_date.isoformat(),
                    "start_date": start_day.isoformat(),
                    "end_date": end_day.isoformat(),
                    "timezone": "UTC",
                    "definition": "inclusive UTC calendar days",
                },
                "funnel_steps": {
                    "landing_visits": landing_visits,
                    "trial_starts": trial_starts,
                    "registrations": registrations,
                    "subscriptions": subscriptions,
                    "paid_conversions": subscriptions,
                },
                "conversion_rates": {
                    "landing_to_trial": round(trial_conversion, 2),
                    "trial_to_registration": round(registration_conversion, 2),
                    "registration_to_subscription": round(subscription_conversion, 2),
                    "overall_conversion": round(overall_conversion, 2),
                },
                "comped_subscriptions": paid_summary["comped_subscriptions"],
                "paid_basis": "settled_payment",
                "cohort": cohort,
                "signup": signup_funnel,
                "by_provider": signup_funnel["by_provider"],
            }

            # PERF-003: store in cache for 5 minutes
            try:
                await cache_manager.set(cache_key, funnel_result, ttl=300)
            except Exception:
                pass  # Redis unavailable — best effort

            return funnel_result

        except Exception as e:
            # Surface infra failures instead of returning {}.
            logger.error("Error getting conversion funnel (%s)", type(e).__name__)
            raise

    async def get_admin_timeseries(
        self,
        db: AsyncSession,
        days: int = 30,
        *,
        include_internal: bool = False,
    ) -> List[Dict[str, Any]]:
        """Return per-day product, user and revenue series for the admin view.

        All buckets are UTC. Empty days are returned with zeros so charts do not
        silently compress gaps into a misleading slope. Refunds use the shared
        refund-date policy, so a refund appears on the day it happened rather
        than rewriting the day of the original payment.
        """
        period_days = max(1, min(days, 365))
        today = datetime.now(timezone.utc).date()
        start_day = today - timedelta(days=period_days - 1)
        start_date = datetime.combine(start_day, datetime.min.time(), tzinfo=timezone.utc)
        days_list = [(start_day + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(period_days)]

        user_filter = exclude_internal_user(
            User.id, include_internal=include_internal
        )
        compilation_filter = exclude_internal_user(
            Compilation.user_id, include_internal=include_internal
        )
        optimization_filter = exclude_internal_user(
            Optimization.user_id, include_internal=include_internal
        )
        event_filter = exclude_internal_event(include_internal=include_internal)
        payment_filter = exclude_internal_user(
            Payment.user_id, include_internal=include_internal
        )

        def _apply(stmt, condition):
            return stmt.where(condition) if condition is not None else stmt

        users_day = func.date_trunc("day", User.created_at).label("day")
        users_rows = (
            await db.execute(
                _apply(
                    select(users_day, func.count(User.id).label("cnt"))
                    .where(User.created_at >= start_date)
                    .group_by(users_day),
                    user_filter,
                )
            )
        ).all()

        comp_day = func.date_trunc("day", Compilation.created_at).label("day")
        comp_rows = (
            await db.execute(
                _apply(
                    select(
                        comp_day,
                        func.count(Compilation.id).label("total"),
                        func.count(Compilation.id).filter(Compilation.status == "completed").label("completed"),
                        func.count(Compilation.id).filter(Compilation.status == "failed").label("failed"),
                    )
                    .where(Compilation.created_at >= start_date)
                    .group_by(comp_day),
                    compilation_filter,
                )
            )
        ).all()

        opt_day = func.date_trunc("day", Optimization.created_at).label("day")
        opt_rows = (
            await db.execute(
                _apply(
                    select(opt_day, func.count(Optimization.id).label("cnt"))
                    .where(Optimization.created_at >= start_date)
                    .group_by(opt_day),
                    optimization_filter,
                )
            )
        ).all()

        events_day = func.date_trunc("day", UsageAnalytics.created_at).label("day")
        event_rows = (
            await db.execute(
                _apply(
                    select(
                        events_day,
                        func.count(UsageAnalytics.id).label("cnt"),
                        func.count(func.distinct(UsageAnalytics.user_id)).label("active_users"),
                    )
                    .where(UsageAnalytics.created_at >= start_date)
                    .group_by(events_day),
                    event_filter,
                )
            )
        ).all()

        payment_day = func.date_trunc("day", Payment.created_at).label("day")
        payment_rows = (
            await db.execute(
                _apply(
                    select(payment_day, func.coalesce(func.sum(Payment.amount), 0).label("amount"))
                    .where(
                        and_(
                            Payment.created_at >= start_date,
                            Payment.currency == "INR",
                            Payment.status.in_(REVENUE_PAYMENT_STATUSES),
                        )
                    )
                    .group_by(payment_day),
                    payment_filter,
                )
            )
        ).all()

        # Refund-date attribution: bucket by ``payment_refunds.created_at``.
        refund_day = func.date_trunc("day", PaymentRefund.created_at).label("day")
        refund_rows = (
            await db.execute(
                _apply(
                    select(
                        refund_day,
                        func.coalesce(func.sum(PaymentRefund.amount), 0).label("amount"),
                    )
                    .join(Payment, PaymentRefund.payment_id == Payment.id)
                    .where(
                        *refund_filters(
                            start=start_date,
                            end=datetime.now(timezone.utc),
                            currency="INR",
                        )
                    )
                    .group_by(refund_day),
                    payment_filter,
                )
            )
        ).all()

        chargebacks = await chargeback_totals(
            db,
            start=start_date,
            end=datetime.now(timezone.utc),
            currency="INR",
            include_internal=include_internal,
        )

        users_map = {row.day.strftime("%Y-%m-%d"): int(row.cnt or 0) for row in users_rows if row.day}
        comp_map = {row.day.strftime("%Y-%m-%d"): int(row.total or 0) for row in comp_rows if row.day}
        comp_completed_map = {row.day.strftime("%Y-%m-%d"): int(row.completed or 0) for row in comp_rows if row.day}
        comp_failed_map = {row.day.strftime("%Y-%m-%d"): int(row.failed or 0) for row in comp_rows if row.day}
        opt_map = {row.day.strftime("%Y-%m-%d"): int(row.cnt or 0) for row in opt_rows if row.day}
        event_map = {row.day.strftime("%Y-%m-%d"): int(row.cnt or 0) for row in event_rows if row.day}
        active_map = {row.day.strftime("%Y-%m-%d"): int(row.active_users or 0) for row in event_rows if row.day}
        payment_map = {row.day.strftime("%Y-%m-%d"): int(row.amount or 0) for row in payment_rows if row.day}
        refund_map = {row.day.strftime("%Y-%m-%d"): int(row.amount or 0) for row in refund_rows if row.day}
        chargeback_map = {
            str(day): int(amount or 0)
            for day, amount in chargebacks["series_minor"].items()
        }

        return [
            {
                "date": day,
                "new_users": users_map.get(day, 0),
                "active_users": active_map.get(day, 0),
                "compilations": comp_map.get(day, 0),
                "completed_compilations": comp_completed_map.get(day, 0),
                "failed_compilations": comp_failed_map.get(day, 0),
                "optimizations": opt_map.get(day, 0),
                "events": event_map.get(day, 0),
                "chargebacks_inr": round(chargeback_map.get(day, 0) / 100, 2),
                "revenue_inr": round(
                    (
                        payment_map.get(day, 0)
                        - refund_map.get(day, 0)
                        - chargeback_map.get(day, 0)
                    )
                    / 100,
                    2,
                ),
            }
            for day in days_list
        ]

    async def get_admin_kpi_trends(
        self,
        db: AsyncSession,
        days: int,
        *,
        system: Mapping[str, Any],
        timeseries: Sequence[Mapping[str, Any]],
        include_internal: bool = False,
        now: datetime | None = None,
    ) -> List[Dict[str, Any]]:
        """Return prior-period deltas and daily sparklines for the KPI cards.

        Snapshot KPIs (total users, active subscriptions) compare the current
        total with the count that existed at the start of the period. Period
        KPIs compare equal-length UTC calendar-day windows. A zero prior
        baseline returns ``percent_delta=None`` instead of infinity. Every
        window uses the same cohort filter and the same paid/MRR definitions as
        the KPI cards they decorate.
        """
        period_days = max(1, min(days, 365))
        _start_day, _end_day, start, current_end, period_days = utc_day_window(
            days, now=now
        )
        (
            _previous_start_day,
            _previous_end_day,
            previous_start,
            previous_end,
            _period_days,
        ) = previous_utc_day_window(days, now=now)
        # ``previous_end`` is the current window's midnight start.
        assert previous_end == start

        user_filter = exclude_internal_user(
            User.id, include_internal=include_internal
        )
        compilation_filter = exclude_internal_user(
            Compilation.user_id, include_internal=include_internal
        )
        optimization_filter = exclude_internal_user(
            Optimization.user_id, include_internal=include_internal
        )
        subscription_filter = exclude_internal_user(
            Subscription.user_id, include_internal=include_internal
        )
        payment_filter = exclude_internal_user(
            Payment.user_id, include_internal=include_internal
        )
        trial_filter = exclude_internal_trial(include_internal=include_internal)

        async def _count(model, *conditions) -> int:
            return int(
                (
                    await db.execute(
                        select(func.count(model.id)).where(*conditions)
                    )
                ).scalar()
                or 0
            )

        previous_total_users = await _count(
            User,
            User.created_at < start,
            *([user_filter] if user_filter is not None else []),
        )
        await _count(
            User,
            User.created_at >= previous_start,
            User.created_at < start,
            *([user_filter] if user_filter is not None else []),
        )
        previous_compilations = await _count(
            Compilation,
            Compilation.created_at >= previous_start,
            Compilation.created_at < start,
            *([compilation_filter] if compilation_filter is not None else []),
        )
        previous_optimizations = await _count(
            Optimization,
            Optimization.created_at >= previous_start,
            Optimization.created_at < previous_end,
            Optimization.is_auto_save.is_not(True),
            Optimization.is_checkpoint.is_not(True),
            *([optimization_filter] if optimization_filter is not None else []),
        )
        previous_trials = await _count(
            DeviceTrial,
            DeviceTrial.created_at >= previous_start,
            DeviceTrial.created_at < previous_end,
            *([trial_filter] if trial_filter is not None else []),
        )
        previous_converted, previous_eligible = await self._trial_conversion_counts(
            db,
            start=previous_start,
            end=previous_end,
            include_internal=include_internal,
        )
        previous_conversion = self._trial_conversion_rate(
            previous_converted, previous_eligible
        )
        previous_active_subscriptions = int(
            (
                await db.execute(
                    select(func.count(Subscription.id)).where(
                        Subscription.status.in_(MRR_SUBSCRIPTION_STATUSES),
                        Subscription.created_at < start,
                        or_(
                            Subscription.current_period_end.is_(None),
                            Subscription.current_period_end >= start,
                        ),
                        *([subscription_filter] if subscription_filter is not None else []),
                    )
                )
            ).scalar()
            or 0
        )
        payer_rows = (
            await db.execute(
                select(func.distinct(Payment.user_id)).where(
                    Payment.status.in_(SETTLED_PAYMENT_STATUSES),
                    *([payment_filter] if payment_filter is not None else []),
                )
            )
        ).all()
        payer_ids = {str(value) for (value,) in payer_rows if value is not None}
        previous_active_user_rows = (
            await db.execute(
                select(Subscription.user_id).where(
                    Subscription.status.in_(MRR_SUBSCRIPTION_STATUSES),
                    Subscription.created_at < start,
                    or_(
                        Subscription.current_period_end.is_(None),
                        Subscription.current_period_end >= start,
                    ),
                    *([subscription_filter] if subscription_filter is not None else []),
                )
            )
        ).all()
        previous_comped = sum(
            1 for (user_id,) in previous_active_user_rows if str(user_id) not in payer_ids
        )
        previous_active_subscriptions = max(
            0, previous_active_subscriptions - previous_comped
        )

        previous_gross = int(
            (
                await db.execute(
                    select(func.coalesce(func.sum(Payment.amount), 0)).where(
                        Payment.created_at >= previous_start,
                        Payment.created_at < start,
                        Payment.currency == "INR",
                        Payment.status.in_(REVENUE_PAYMENT_STATUSES),
                        *([payment_filter] if payment_filter is not None else []),
                    )
                )
            ).scalar()
            or 0
        )
        previous_refunds = int(
            (
                await db.execute(
                    select(func.coalesce(func.sum(PaymentRefund.amount), 0))
                    .join(Payment, PaymentRefund.payment_id == Payment.id)
                    .where(
                        *refund_filters(
                            start=previous_start,
                            end=start,
                            currency="INR",
                        ),
                        *([payment_filter] if payment_filter is not None else []),
                    )
                )
            ).scalar()
            or 0
        )
        previous_chargebacks = await chargeback_totals(
            db,
            start=previous_start,
            end=start,
            currency="INR",
            include_internal=include_internal,
        )
        previous_revenue = round(
            (
                previous_gross
                - previous_refunds
                - int(previous_chargebacks["total_minor"])
            )
            / 100,
            2,
        )

        trial_day = func.date_trunc("day", DeviceTrial.created_at).label("day")
        trial_rows = (
            await db.execute(
                select(trial_day, func.count(DeviceTrial.id).label("cnt"))
                .where(
                    DeviceTrial.created_at >= start,
                    DeviceTrial.created_at < current_end,
                    *([trial_filter] if trial_filter is not None else []),
                )
                .group_by(trial_day)
            )
        ).all()
        trial_map = {row.day.strftime("%Y-%m-%d"): int(row.cnt or 0) for row in trial_rows if row.day}

        converted_rows = (
            await db.execute(
                select(trial_day, func.count(DeviceTrial.id).label("cnt"))
                .join(
                    TrialAttribution,
                    TrialAttribution.trial_id == DeviceTrial.id,
                )
                .where(
                    DeviceTrial.created_at >= start,
                    DeviceTrial.created_at < current_end,
                    TrialAttribution.paid_at.is_not(None),
                    *([trial_filter] if trial_filter is not None else []),
                )
                .group_by(trial_day)
            )
        ).all()
        converted_map = {
            row.day.strftime("%Y-%m-%d"): int(row.cnt or 0)
            for row in converted_rows
            if row.day
        }

        # Active-subscription sparkline: reconstruct a daily snapshot from the
        # current active rows. This is an approximation (status history is not
        # stored), so the final point is pinned to the authoritative KPI value.
        active_rows = (
            await db.execute(
                select(
                    Subscription.user_id,
                    Subscription.created_at,
                    Subscription.current_period_end,
                ).where(
                    Subscription.status.in_(MRR_SUBSCRIPTION_STATUSES),
                    *([subscription_filter] if subscription_filter is not None else []),
                )
            )
        ).all()
        active_rows = [
            (created_at, period_end)
            for user_id, created_at, period_end in active_rows
            if str(user_id) in payer_ids
        ]

        def sparkline(
            metric: str,
            *,
            cumulative_from: int | None = None,
            current: float | int | None = None,
        ) -> List[Dict[str, Any]]:
            points: List[Dict[str, Any]] = []
            running = cumulative_from
            for point in timeseries:
                day = str(point["date"])
                if metric == "total_users":
                    running = int(running or 0) + int(point.get("new_users") or 0)
                    value: float | int = running
                elif metric == "active_subscriptions":
                    day_end = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
                    value = sum(
                        1
                        for created_at, period_end in active_rows
                        if created_at < day_end and (period_end is None or period_end >= day_end)
                    )
                elif metric == "trial_users":
                    value = trial_map.get(day, 0)
                elif metric == "conversion_rate":
                    day_trials = int(trial_map.get(day, 0))
                    day_converted = int(converted_map.get(day, 0))
                    value = (
                        min((day_converted / day_trials * 100), 100.0)
                        if day_trials > 0
                        else 0.0
                    )
                else:
                    value = point.get(metric, 0)
                points.append({
                    "date": day,
                    "value": round(float(value), 2) if metric in ("revenue_inr", "conversion_rate") else int(value),
                })
            # The KPI window starts at now - days, while the daily series starts
            # at midnight of the first day. A record in that partial-day gap is
            # in the KPI but would otherwise be missing from the sparkline. Add
            # the residual to the last point so the series and the card agree.
            # Only additive metrics are reconciled: a rate such as conversion is
            # a daily ratio, not a sum, so it is never residual-adjusted.
            if points and current is not None:
                residual = float(current) - sum(float(point["value"]) for point in points)
                if metric == "revenue_inr":
                    points[-1]["value"] = round(float(points[-1]["value"]) + residual, 2)
                else:
                    points[-1]["value"] = max(0, int(points[-1]["value"]) + int(round(residual)))
            if metric == "active_subscriptions" and points:
                points[-1]["value"] = int(system["active_subscriptions"])
            if metric == "total_users" and points:
                points[-1]["value"] = int(system["total_users"])
            return points

        def trend(
            key: str,
            label: str,
            unit: str,
            current: float | int,
            previous: float | int,
            points: List[Dict[str, Any]],
        ) -> Dict[str, Any]:
            float_units = ("currency", "percent")
            current_value = float(current) if unit in float_units else int(current)
            previous_value = float(previous) if unit in float_units else int(previous)
            absolute = (
                round(current_value - previous_value, 2)
                if unit in float_units
                else int(current_value - previous_value)
            )
            percent = round((absolute / previous_value) * 100, 1) if previous_value > 0 else None
            return {
                "key": key,
                "label": label,
                "unit": unit,
                "current": current_value,
                "previous": previous_value,
                "absolute_delta": absolute,
                "percent_delta": percent,
                "baseline_zero": previous_value == 0,
                "sparkline": points,
            }

        return [
            trend(
                "total_users", "Total users", "count", system["total_users"], previous_total_users,
                sparkline("total_users", cumulative_from=previous_total_users),
            ),
            trend(
                "active_subscriptions", "Active subscriptions", "count", system["active_subscriptions"],
                previous_active_subscriptions, sparkline("active_subscriptions"),
            ),
            trend(
                "total_revenue_inr", "Revenue", "currency", system["total_revenue_inr"],
                previous_revenue, sparkline("revenue_inr", current=system["total_revenue_inr"]),
            ),
            trend(
                "total_compilations", "Compilations", "count", system["total_compilations"],
                previous_compilations, sparkline("compilations", current=system["total_compilations"]),
            ),
            trend(
                "total_optimizations", "Optimizations", "count", system["total_optimizations"],
                previous_optimizations, sparkline("optimizations", current=system["total_optimizations"]),
            ),
            trend(
                "trial_users", "Trial users", "count", system["trial_users"], previous_trials,
                sparkline("trial_users", current=system["trial_users"]),
            ),
            trend(
                "conversion_rate", "Trial → paid", "percent", system["conversion_rate"],
                previous_conversion, sparkline("conversion_rate"),
            ),
        ]

    async def get_admin_top_features(
        self,
        db: AsyncSession,
        days: int = 30,
        limit: int = 10,
        *,
        include_internal: bool = False,
        now: datetime | None = None,
    ) -> List[Dict[str, Any]]:
        """Rank feature labels, falling back to the event action when unlabelled."""
        _start_day, _end_day, start_date, end_date, _period_days = utc_day_window(
            days, now=now
        )
        feature_expr = func.coalesce(
            UsageAnalytics.event_metadata["feature"].as_string(),
            UsageAnalytics.action,
        )
        conditions = [
            UsageAnalytics.created_at >= start_date,
            UsageAnalytics.created_at < end_date,
        ]
        event_filter = exclude_internal_event(include_internal=include_internal)
        if event_filter is not None:
            conditions.append(event_filter)
        rows = (
            await db.execute(
                select(
                    feature_expr.label("feature"),
                    func.count(UsageAnalytics.id).label("cnt"),
                    func.max(UsageAnalytics.created_at).label("last_used_at"),
                )
                .where(*conditions)
                .group_by(feature_expr)
                .order_by(func.count(UsageAnalytics.id).desc())
                .limit(max(1, min(limit, 50)))
            )
        ).all()
        return [
            {
                "feature": str(row.feature or "unknown"),
                "count": int(row.cnt or 0),
                "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
            }
            for row in rows
        ]

    async def get_admin_recent_events(
        self, db: AsyncSession, limit: int = 25, offset: int = 0
    ) -> List[Dict[str, Any]]:
        """Return redacted first-party events for the admin activity stream."""
        rows = (
            await db.execute(
                select(UsageAnalytics)
                .order_by(UsageAnalytics.created_at.desc())
                .limit(max(1, min(limit, 100)))
                .offset(max(0, offset))
            )
        ).scalars().all()
        return [
            {
                "id": str(event.id),
                "action": event.action,
                "user_id": str(event.user_id) if event.user_id else None,
                "metadata": redact_metadata(event.event_metadata or {}),
                "created_at": event.created_at.isoformat() if event.created_at else None,
            }
            for event in rows
        ]

    async def get_admin_operations(
        self, db: AsyncSession, *, include_internal: bool = False
    ) -> Dict[str, int]:
        """24-hour operational counters useful before opening a queue dashboard."""
        since = datetime.now(timezone.utc) - timedelta(hours=24)
        status_conditions = [Compilation.created_at >= since]
        compilation_filter = exclude_internal_user(
            Compilation.user_id, include_internal=include_internal
        )
        if compilation_filter is not None:
            status_conditions.append(compilation_filter)
        status_rows = (
            await db.execute(
                select(Compilation.status, func.count(Compilation.id).label("cnt"))
                .where(*status_conditions)
                .group_by(Compilation.status)
            )
        ).all()
        status_counts = {str(row.status or "unknown"): int(row.cnt or 0) for row in status_rows}
        webhook_failures = (
            await db.execute(
                select(func.count(BillingWebhookEvent.id)).where(
                    and_(
                        BillingWebhookEvent.status == "failed",
                        BillingWebhookEvent.received_at >= since,
                    )
                )
            )
        ).scalar() or 0
        active_conditions = [
            UsageAnalytics.created_at >= since,
            UsageAnalytics.user_id.is_not(None),
        ]
        event_filter = exclude_internal_event(include_internal=include_internal)
        if event_filter is not None:
            active_conditions.append(event_filter)
        active_users = (
            await db.execute(
                select(func.count(func.distinct(UsageAnalytics.user_id))).where(
                    *active_conditions
                )
            )
        ).scalar() or 0
        return {
            "queued_jobs": status_counts.get("queued", 0) + status_counts.get("pending", 0),
            "processing_jobs": status_counts.get("processing", 0) + status_counts.get("running", 0),
            "failed_jobs_24h": status_counts.get("failed", 0),
            "completed_jobs_24h": status_counts.get("completed", 0),
            "webhook_failures_24h": int(webhook_failures),
            "active_users_24h": int(active_users),
        }

    async def track_compilation_event(
        self,
        db: AsyncSession,
        user_id: Optional[UUID],
        device_fingerprint: Optional[str],
        compilation_id: str,
        status: str,
        compilation_time: Optional[float] = None,
        ip_address: Optional[str] = None
    ) -> bool:
        """Track one compile event per durable job.

        Template id and plan are resolved from the durable ``Compilation`` row
        (or the account's server-owned plan) rather than from the browser. The
        event id is ``compile:<job_id>`` for every status: admission, a worker
        terminal commit and a client callback all update the same row, so
        retries and multi-surface reporting cannot inflate compile counts. The
        event still matches exactly one ``Compilation`` row.
        """
        normalized_status = (status or "").strip().lower()[:32] or "unknown"
        template_id: Optional[str] = None
        plan: Optional[str] = None
        try:
            row = (
                await db.execute(
                    select(Compilation.template_id, Compilation.plan_family)
                    .where(Compilation.job_id == compilation_id)
                    .limit(1)
                )
            ).first()
            if row is not None:
                template_id = str(row.template_id) if row.template_id else None
                plan = row.plan_family
            if not plan and user_id:
                plan_row = await db.execute(
                    select(User.subscription_plan).where(User.id == user_id)
                )
                plan = resolve_plan_family(plan_row.scalar_one_or_none())
        except Exception as exc:  # pragma: no cover - attribution is best effort
            logger.debug("Compile event attribution failed (%s)", type(exc).__name__)
        if not plan:
            plan = "anonymous" if not user_id else "free"

        event_id = f"compile:{compilation_id}"
        metadata = {
            "compilation_id": compilation_id,
            "status": normalized_status,
            "compilation_time": compilation_time,
            "template_id": template_id,
            "plan": plan,
            "event_id": event_id,
        }
        try:
            # Serialize concurrent admission/terminal/client callbacks for the
            # same job so the SELECT-then-INSERT path cannot create a duplicate.
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"compile-event:{compilation_id}"},
            )
            existing = (
                await db.execute(
                    select(UsageAnalytics)
                    .where(
                        UsageAnalytics.action == "compile",
                        UsageAnalytics.event_metadata["event_id"].as_string()
                        == event_id,
                    )
                    .order_by(UsageAnalytics.created_at.asc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if existing is not None:
                existing.event_metadata = {
                    **(existing.event_metadata or {}),
                    **metadata,
                }
                existing.user_id = existing.user_id or user_id
                existing.device_fingerprint = (
                    existing.device_fingerprint or device_fingerprint
                )
                await db.commit()
                return True
        except Exception as exc:
            await db.rollback()
            logger.warning(
                "Compile event upsert failed (%s)", type(exc).__name__
            )
            return False

        return await self.track_event(
            db=db,
            event_type="compile",
            user_id=user_id,
            device_fingerprint=device_fingerprint,
            metadata=metadata,
            ip_address=ip_address
        )

    async def track_optimization_event(
        self,
        db: AsyncSession,
        user_id: Optional[UUID],
        optimization_id: str,
        provider: str,
        model: str,
        tokens_used: Optional[int] = None,
        ip_address: Optional[str] = None
    ) -> bool:
        """Track optimization-specific events. Returns True on success."""
        metadata = {
            "optimization_id": optimization_id,
            "provider": provider,
            "model": model,
            "tokens_used": tokens_used
        }

        return await self.track_event(
            db=db,
            event_type="optimize",
            user_id=user_id,
            metadata=metadata,
            ip_address=ip_address
        )

    async def track_user_journey_event(
        self,
        db: AsyncSession,
        event_type: str,
        user_id: Optional[UUID] = None,
        device_fingerprint: Optional[str] = None,
        page: Optional[str] = None,
        page_key: Optional[str] = None,
        experiment: Optional[str] = None,
        variant: Optional[str] = None,
        device_class: Optional[str] = None,
        feature: Optional[str] = None,
        country: Optional[str] = None,
        route: Optional[str] = None,
        ui_locale: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None
    ) -> bool:
        """Track user journey events (page views, feature usage, etc.). Returns True on success.

        Landing attribution fields are bounded to low-cardinality values and
        stored only in the existing JSON metadata column, so no migration or new
        identifier table is needed. Missing variants stay absent rather than
        being imputed as a control group.

        ``route`` is an optional, already-canonicalized page label used by the
        admin path report. It is re-sanitized here so a direct caller cannot
        persist a query string, share token, or document identifier.

        ``ui_locale`` is the visitor's explicit UI-chrome language enum; only
        canonical supported values are stored so localization reporting stays
        low-cardinality and never infers language from other attributes.
        """
        metadata = {}
        if page:
            metadata["page"] = page
        if route:
            metadata["route"] = sanitize_path_route(route)
        if page_key:
            normalized_page_key = normalize_page_key(page_key)
            if normalized_page_key is not None:
                metadata["page_key"] = normalized_page_key
        if experiment:
            normalized_experiment = normalize_experiment(experiment)
            if normalized_experiment is not None:
                metadata["experiment"] = normalized_experiment
        if variant:
            normalized_variant = normalize_variant(variant)
            if normalized_variant is not None:
                metadata["variant"] = normalized_variant
        if device_class:
            metadata["device_class"] = normalize_device_class(device_class, user_agent)
        if feature:
            metadata["feature"] = feature
        normalized_country = normalize_country_code(country)
        if normalized_country is not None:
            metadata["country"] = normalized_country
        normalized_locale = normalize_ui_locale(ui_locale)
        if normalized_locale is not None:
            metadata["ui_locale"] = normalized_locale

        return await self.track_event(
            db=db,
            event_type=event_type,
            user_id=user_id,
            device_fingerprint=device_fingerprint,
            metadata=metadata,
            ip_address=ip_address,
            user_agent=user_agent
        )


# Global analytics service instance
analytics_service = AnalyticsService()
