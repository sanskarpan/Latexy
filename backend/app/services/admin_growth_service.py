"""Activation, retention, AI-cost, and dimension-filtered analytics."""

from __future__ import annotations

import hashlib
import json
import re
import statistics
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.redis import cache_manager
from ..database import models
from .analytics_definitions import (
    PAID_CONVERSION_PAYMENT_STATUSES,
    cohort_context,
    exclude_internal_event,
    exclude_internal_user,
)
from .signup_funnel_service import provider_from_auth_id, signup_funnel_service

User = models.User
Resume = models.Resume
Compilation = models.Compilation
Optimization = models.Optimization
UsageAnalytics = models.UsageAnalytics
Payment = models.Payment

ACTIVATION_STEPS = (
    ("signup", "Signup"),
    ("first_resume", "First résumé"),
    ("first_compile", "First compile"),
    ("first_export", "First export"),
    ("first_optimize", "First AI optimize"),
    ("first_paid", "First paid"),
)
ACTIVATION_WINDOWS = (7, 30, 90)
ACTIVATION_EVENT_KEYS = tuple(key for key, _label in ACTIVATION_STEPS if key != "signup")
ACTIVATION_SOURCES = {
    "signup": ("users.created_at", "Account creation; anonymous trials are excluded."),
    "first_resume": ("resumes.created_at", "First résumé created by the account."),
    "first_compile": ("compilations.status = completed", "First successful compilation."),
    "first_export": (
        "usage_analytics.action = export",
        "First server-recorded export; PostHog is not required.",
    ),
    "first_optimize": ("optimizations.created_at", "First AI optimization run."),
    "first_paid": ("payments.status in paid/captured/partially_refunded/refunded", "First settled payment."),
}

MIN_SEGMENT_SIZE = 5
TIMESERIES_METRICS = frozenset(
    {"events", "compilations", "optimizations", "revenue", "new_users", "active_users"}
)
TIMESERIES_DIMENSIONS = frozenset({"plan", "provider", "feature", "signup_cohort"})
TIMESERIES_CACHE_TTL_SECONDS = 60
MAX_BREAKDOWN_GROUPS = 50


def _day(value: datetime | date | None) -> date | None:
    if value is None:
        return None
    return value.date() if isinstance(value, datetime) else value


def _pct(value: int, total: int) -> float:
    return round((value / total) * 100, 2) if total else 0.0


def _month_label(value: datetime | date) -> str:
    return f"{value.year:04d}-{value.month:02d}"


def _month_bounds(month: str) -> tuple[datetime, datetime]:
    """Return the UTC [start, end) bounds for a strict YYYY-MM label."""
    if not isinstance(month, str) or re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month) is None:
        raise ValueError("signup cohort must use the YYYY-MM format")
    year = int(month[:4])
    month_number = int(month[5:])
    start = datetime(year, month_number, 1, tzinfo=timezone.utc)
    if month_number == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(year, month_number + 1, 1, tzinfo=timezone.utc)
    return start, end


def _median(values: list[float]) -> float | None:
    return float(statistics.median(values)) if values else None


def _percentile(values: list[int], percentile: int) -> float | None:
    """Nearest-rank percentile over an already-concrete sample.

    Nearest rank is deliberate: event counts are integers, so an interpolated
    p95 would report a per-user event count that no user actually had.
    """
    if not values:
        return None
    ordered = sorted(values)
    rank = max(0, (len(ordered) * percentile + 99) // 100 - 1)
    return float(ordered[min(rank, len(ordered) - 1)])


async def _cache_get(key: str) -> dict[str, Any] | None:
    try:
        cached = await cache_manager.get(key)
    except Exception:
        return None
    return cached if isinstance(cached, dict) else None


async def _cache_set(key: str, value: dict[str, Any]) -> None:
    try:
        await cache_manager.set(key, value, ttl=TIMESERIES_CACHE_TTL_SECONDS)
    except Exception:
        pass


async def _provider_map(db: AsyncSession, user_ids: Iterable[str]) -> dict[str, str]:
    """Best-effort Better Auth provider map; unknown users stay unlabelled."""
    ids = [str(item) for item in user_ids]
    if not ids:
        return {}
    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    text('SELECT "userId", "providerId" FROM account WHERE "userId" = ANY(:ids)'),
                    {"ids": ids},
                )
            ).all()
        result: dict[str, str] = {}
        for user_id, provider in rows:
            if user_id and provider and user_id not in result:
                result[user_id] = str(provider)
        return result
    except Exception as exc:
        raise RuntimeError("Auth provider lookup failed") from exc


async def _provider_user_ids(db: AsyncSession, provider: str) -> list[str]:
    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    text('SELECT "userId" FROM account WHERE "providerId" = :provider'),
                    {"provider": provider},
                )
            ).all()
        return [str(row[0]) for row in rows if row[0]]
    except Exception as exc:
        raise RuntimeError("Auth provider lookup failed") from exc


async def _first_events(
    db: AsyncSession, user_ids: list[str]
) -> dict[str, dict[str, datetime | None]]:
    if not user_ids:
        return {}
    first: dict[str, dict[str, datetime | None]] = {
        user_id: {
            "first_resume": None,
            "first_compile": None,
            "first_export": None,
            "first_optimize": None,
            "first_paid": None,
        }
        for user_id in user_ids
    }

    async def _assign(key: str, rows) -> None:
        for user_id, timestamp in rows:
            if user_id and str(user_id) in first:
                first[str(user_id)][key] = timestamp

    await _assign(
        "first_resume",
        (
            await db.execute(
                select(Resume.user_id, func.min(Resume.created_at))
                .where(Resume.user_id.in_(user_ids))
                .group_by(Resume.user_id)
            )
        ).all(),
    )
    await _assign(
        "first_compile",
        (
            await db.execute(
                select(Compilation.user_id, func.min(Compilation.created_at))
                .where(Compilation.user_id.in_(user_ids), Compilation.status == "completed")
                .group_by(Compilation.user_id)
            )
        ).all(),
    )
    await _assign(
        "first_export",
        (
            await db.execute(
                select(UsageAnalytics.user_id, func.min(UsageAnalytics.created_at))
                .where(
                    UsageAnalytics.user_id.in_(user_ids),
                    UsageAnalytics.action.ilike("%export%"),
                )
                .group_by(UsageAnalytics.user_id)
            )
        ).all(),
    )
    await _assign(
        "first_optimize",
        (
            await db.execute(
                select(Optimization.user_id, func.min(Optimization.created_at))
                .where(Optimization.user_id.in_(user_ids))
                .group_by(Optimization.user_id)
            )
        ).all(),
    )
    await _assign(
        "first_paid",
        (
            await db.execute(
                select(Payment.user_id, func.min(Payment.created_at))
                .where(
                    Payment.user_id.in_(user_ids),
                    Payment.status.in_(PAID_CONVERSION_PAYMENT_STATUSES),
                )
                .group_by(Payment.user_id)
            )
        ).all(),
    )
    return first


class AdminGrowthService:
    async def activation(
        self,
        db: AsyncSession,
        *,
        days: int = 30,
        plan: str | None = None,
        provider: str | None = None,
        activation_window_days: int = 30,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        days = max(1, min(days, 365))
        activation_window_days = max(1, min(activation_window_days, 365))
        now = datetime.now(timezone.utc)
        from .analytics_definitions import utc_day_window

        _start_day, _end_day, start, _end_at, days = utc_day_window(days, now=now)
        stmt = select(
            User.id, User.subscription_plan, User.created_at, User.auth_provider
        ).where(User.created_at >= start)
        internal_filter = exclude_internal_user(
            User.id, include_internal=include_internal
        )
        if internal_filter is not None:
            stmt = stmt.where(internal_filter)
        if plan:
            stmt = stmt.where(User.subscription_plan == plan)
        users = (await db.execute(stmt)).all()
        providers = await _provider_map(db, [row[0] for row in users])

        def _effective_provider(user_id: str, stored: str | None) -> str:
            normalized = provider_from_auth_id(stored) if stored else "unknown"
            if normalized != "unknown":
                return normalized
            return provider_from_auth_id(providers.get(user_id))

        if provider:
            provider_filter = provider_from_auth_id(provider)
            users = [
                row
                for row in users
                if _effective_provider(str(row[0]), row.auth_provider) == provider_filter
            ]
        user_ids = [str(row[0]) for row in users]
        first = await _first_events(db, user_ids)
        signup_times = {
            str(user_id): created_at
            for user_id, _plan_id, created_at, _auth_provider in users
            if created_at
        }
        cohort_ids = set(signup_times)

        def _reached_for_window(window_days: int) -> dict[str, set[str]]:
            reached: dict[str, set[str]] = {key: set() for key, _label in ACTIVATION_STEPS}
            reached["signup"] = set(cohort_ids)
            for user_id in cohort_ids:
                signup_at = signup_times[user_id]
                deadline = signup_at + timedelta(days=window_days)
                for key in ACTIVATION_EVENT_KEYS:
                    timestamp = first.get(user_id, {}).get(key)
                    if timestamp is not None and signup_at <= timestamp <= deadline:
                        reached[key].add(user_id)
            return reached

        primary_reached = _reached_for_window(activation_window_days)
        window_reached = {window: _reached_for_window(window) for window in ACTIVATION_WINDOWS}
        cohort_size = len(cohort_ids)

        def _event_time(user_id: str, key: str) -> datetime | None:
            if key == "signup":
                return signup_times.get(user_id)
            return first.get(user_id, {}).get(key)

        def _build_steps(reached: dict[str, set[str]]) -> list[dict[str, Any]]:
            steps: list[dict[str, Any]] = []
            previous_key = "signup"
            previous_set = reached["signup"]
            for key, label in ACTIVATION_STEPS:
                current = reached[key]
                if key == "signup":
                    steps.append(
                        {
                            "key": key,
                            "label": label,
                            "count": len(current),
                            "from_previous": 100.0,
                            "from_signup": 100.0,
                            "drop_off": 0,
                            "drop_off_pct": 0.0,
                            "median_seconds_from_previous": None,
                            "median_days_from_previous": None,
                        }
                    )
                    previous_key = key
                    previous_set = current
                    continue

                numerator = len(current & previous_set)
                drop_off = len(previous_set - current)
                gaps = [
                    (end - start_time).total_seconds()
                    for user_id in current & previous_set
                    if (start_time := _event_time(user_id, previous_key)) is not None
                    and (end := _event_time(user_id, key)) is not None
                    and end >= start_time
                ]
                median_seconds = _median(gaps)
                steps.append(
                    {
                        "key": key,
                        "label": label,
                        "count": len(current),
                        "from_previous": _pct(numerator, len(previous_set)),
                        "from_signup": _pct(len(current), cohort_size),
                        "drop_off": drop_off,
                        "drop_off_pct": _pct(drop_off, len(previous_set)),
                        "median_seconds_from_previous": (
                            round(median_seconds, 2) if median_seconds is not None else None
                        ),
                        "median_days_from_previous": (
                            round(median_seconds / 86_400, 2) if median_seconds is not None else None
                        ),
                    }
                )
                previous_key = key
                previous_set = current
            return steps

        def _segment(label: str, ids: list[str]) -> dict[str, Any]:
            id_set = set(ids)
            return {
                "label": label,
                "users": len(ids),
                "steps": {key: len(primary_reached[key] & id_set) for key, _label in ACTIVATION_STEPS},
                "windows": {
                    str(window): {
                        key: len(window_reached[window][key] & id_set) for key, _label in ACTIVATION_STEPS
                    }
                    for window in ACTIVATION_WINDOWS
                },
            }

        def _segment_rows(grouped: dict[str, list[str]]) -> tuple[list[dict[str, Any]], int]:
            visible: list[dict[str, Any]] = []
            hidden = 0
            for label, ids in sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0])):
                if len(ids) < MIN_SEGMENT_SIZE:
                    hidden += 1
                    continue
                visible.append(_segment(label, ids))
            return visible, hidden

        by_plan: dict[str, list[str]] = defaultdict(list)
        by_provider: dict[str, list[str]] = defaultdict(list)
        by_signup_cohort: dict[str, list[str]] = defaultdict(list)
        for user_id, plan_id, created_at, auth_provider in users:
            uid = str(user_id)
            by_plan[plan_id or "free"].append(uid)
            by_provider[_effective_provider(uid, auth_provider)].append(uid)
            if created_at is not None:
                by_signup_cohort[_month_label(created_at)].append(uid)

        plan_rows, hidden_plan = _segment_rows(by_plan)
        provider_rows, hidden_provider = _segment_rows(by_provider)
        cohort_rows, hidden_cohort = _segment_rows(by_signup_cohort)

        # Signup start -> complete -> verified, with provider segments,
        # OAuth-failure counters and median time-to-verify. This is separate
        # from the activation milestones above: it only uses aggregate funnel
        # events plus server-derived accounts, never document content.
        signup_metrics = await signup_funnel_service.signup_funnel(
            db,
            days=days,
            plan=plan,
            provider=provider,
            include_internal=include_internal,
        )

        reconciliation = {
            "signup": {"source": ACTIVATION_SOURCES["signup"][0], "users": cohort_size},
        }
        for key in ACTIVATION_EVENT_KEYS:
            reconciliation[key] = {
                "source": ACTIVATION_SOURCES[key][0],
                "users": sum(1 for user_id in cohort_ids if first.get(user_id, {}).get(key) is not None),
            }

        return {
            "period_days": days,
            "activation_window_days": activation_window_days,
            "cohort": await cohort_context(db, include_internal=include_internal),
            "cohort_size": cohort_size,
            "steps": _build_steps(primary_reached),
            "windows": {
                str(window): {
                    "window_days": window,
                    "cohort_size": cohort_size,
                    "steps": _build_steps(window_reached[window]),
                }
                for window in ACTIVATION_WINDOWS
            },
            "by_plan": plan_rows,
            "by_provider": provider_rows,
            "by_signup_cohort": cohort_rows,
            "signup_funnel": signup_metrics,
            "suppressed_segments": {
                "plan": hidden_plan,
                "provider": hidden_provider,
                "signup_cohort": hidden_cohort,
            },
            "minimum_segment_size": MIN_SEGMENT_SIZE,
            "milestone_definitions": [
                {"key": key, "label": label, "source": ACTIVATION_SOURCES[key][0], "definition": ACTIVATION_SOURCES[key][1]}
                for key, label in ACTIVATION_STEPS
            ],
            "reconciliation": reconciliation,
            "generated_at": now.isoformat(),
        }

    async def retention(
        self,
        db: AsyncSession,
        *,
        weeks: int = 8,
        signup_month: str | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        weeks = max(1, min(weeks, 26))
        now = datetime.now(timezone.utc)
        cohort_bounds = _month_bounds(signup_month) if signup_month else None
        if cohort_bounds is not None:
            user_start, month_end = cohort_bounds
            user_end = min(month_end, now)
            activity_start = user_start
            activity_end = min(now, user_end + timedelta(days=max(weeks * 7, 14)))
        else:
            user_start = now - timedelta(days=weeks * 7)
            user_end = now
            activity_start = user_start
            activity_end = now

        user_conditions = [User.created_at >= user_start, User.created_at <= user_end]
        internal_filter = exclude_internal_user(
            User.id, include_internal=include_internal
        )
        if internal_filter is not None:
            user_conditions.append(internal_filter)
        users = (
            await db.execute(select(User.id, User.created_at).where(*user_conditions))
        ).all()
        user_ids = [str(row[0]) for row in users]
        signup = {str(user_id): created_at for user_id, created_at in users if created_at}
        active: dict[str, set[date]] = defaultdict(set)
        if user_ids:
            day_exprs = [
                select(UsageAnalytics.user_id, func.date_trunc("day", UsageAnalytics.created_at))
                .where(
                    UsageAnalytics.user_id.in_(user_ids),
                    UsageAnalytics.created_at >= activity_start,
                    UsageAnalytics.created_at <= activity_end,
                )
                .distinct(),
                select(Compilation.user_id, func.date_trunc("day", Compilation.created_at))
                .where(
                    Compilation.user_id.in_(user_ids),
                    Compilation.status == "completed",
                    Compilation.created_at >= activity_start,
                    Compilation.created_at <= activity_end,
                )
                .distinct(),
                select(Optimization.user_id, func.date_trunc("day", Optimization.created_at))
                .where(
                    Optimization.user_id.in_(user_ids),
                    Optimization.created_at >= activity_start,
                    Optimization.created_at <= activity_end,
                )
                .distinct(),
                select(Resume.user_id, func.date_trunc("day", Resume.updated_at))
                .where(
                    Resume.user_id.in_(user_ids),
                    Resume.updated_at >= activity_start,
                    Resume.updated_at <= activity_end,
                )
                .distinct(),
            ]
            for stmt in day_exprs:
                for user_id, timestamp in (await db.execute(stmt)).all():
                    day = _day(timestamp)
                    if user_id and day is not None:
                        active[str(user_id)].add(day)

        def _cell(ids: list[str], retained: int, denominator: int) -> dict[str, Any]:
            return {
                "count": retained,
                "eligible": denominator,
                "numerator": retained,
                "denominator": denominator,
                "cohort_size": len(ids),
                "rate": _pct(retained, denominator) if denominator >= MIN_SEGMENT_SIZE else None,
            }

        def _day_cell(ids: list[str], offset: int) -> dict[str, Any]:
            eligible = [user_id for user_id in ids if signup[user_id] + timedelta(days=offset) <= now]
            retained = sum(
                1
                for user_id in eligible
                if (signup[user_id].date() + timedelta(days=offset)) in active.get(user_id, set())
            )
            return _cell(ids, retained, len(eligible))

        def _range_cell(ids: list[str], start_offset: int, end_offset: int) -> dict[str, Any]:
            eligible = [
                user_id for user_id in ids if signup[user_id] + timedelta(days=end_offset) <= now
            ]
            retained = 0
            for user_id in eligible:
                base = signup[user_id].date()
                first_day = base + timedelta(days=start_offset)
                last_day = base + timedelta(days=end_offset)
                if any(first_day <= activity_day <= last_day for activity_day in active.get(user_id, set())):
                    retained += 1
            return _cell(ids, retained, len(eligible))

        def _w2_plus_cell(ids: list[str]) -> dict[str, Any]:
            eligible = [user_id for user_id in ids if signup[user_id] + timedelta(days=14) <= now]
            retained = sum(
                1
                for user_id in eligible
                if any(
                    activity_day >= signup[user_id].date() + timedelta(days=14)
                    for activity_day in active.get(user_id, set())
                )
            )
            return _cell(ids, retained, len(eligible))

        def _weekly_curve(ids: list[str]) -> list[dict[str, Any]]:
            return [
                {
                    "week": week,
                    **_range_cell(ids, week * 7, week * 7 + 6),
                }
                for week in range(1, weeks + 1)
            ]

        def _cohort_cells(ids: list[str]) -> dict[str, Any]:
            return {
                "d1": _day_cell(ids, 1),
                "d7": _day_cell(ids, 7),
                "d30": _day_cell(ids, 30),
                "w1": _range_cell(ids, 7, 13),
                "w2_plus": _w2_plus_cell(ids),
                "weekly": _weekly_curve(ids),
            }

        def _point(label: str, cell: dict[str, Any]) -> dict[str, Any]:
            return {
                "cohort": label,
                "cohort_size": cell["cohort_size"],
                "numerator": cell["numerator"],
                "denominator": cell["denominator"],
                "rate": cell["rate"],
            }

        def _aggregate(cells: list[dict[str, Any]]) -> dict[str, Any]:
            numerator = sum(cell["numerator"] for cell in cells)
            denominator = sum(cell["denominator"] for cell in cells)
            cohort_size = sum(cell["cohort_size"] for cell in cells)
            return {
                "numerator": numerator,
                "denominator": denominator,
                "cohort_size": cohort_size,
                "count": numerator,
                "eligible": denominator,
                "rate": _pct(numerator, denominator) if denominator >= MIN_SEGMENT_SIZE else None,
            }

        weekly_groups: dict[date, list[str]] = defaultdict(list)
        monthly_groups: dict[str, list[str]] = defaultdict(list)
        for user_id, created_at in signup.items():
            cohort_day = _day(created_at)
            if cohort_day is None:
                continue
            monday = cohort_day - timedelta(days=cohort_day.weekday())
            weekly_groups[monday].append(user_id)
            monthly_groups[_month_label(created_at)].append(user_id)

        weekly_rows: list[dict[str, Any]] = []
        hidden_weekly = 0
        for week_start, ids in sorted(weekly_groups.items()):
            if len(ids) < MIN_SEGMENT_SIZE:
                hidden_weekly += 1
                continue
            weekly_rows.append(
                {
                    "week_start": week_start.isoformat(),
                    "cohort_size": len(ids),
                    **_cohort_cells(ids),
                }
            )

        monthly_rows: list[dict[str, Any]] = []
        hidden_monthly = 0
        for month, ids in sorted(monthly_groups.items()):
            if len(ids) < MIN_SEGMENT_SIZE:
                hidden_monthly += 1
                continue
            monthly_rows.append(
                {
                    "signup_month": month,
                    "cohort_size": len(ids),
                    **_cohort_cells(ids),
                }
            )

        measure_cells = {
            key: [row[key] for row in weekly_rows]
            for key in ("d1", "d7", "d30", "w1", "w2_plus")
        }
        curves = {
            key: [_point(row["week_start"], row[key]) for row in weekly_rows]
            for key in measure_cells
        }
        curves["weekly"] = [
            {
                "week": week,
                **_aggregate([row["weekly"][week - 1] for row in weekly_rows]),
            }
            for week in range(1, weeks + 1)
            if weekly_rows
        ]

        overall = {
            "cohort_size": sum(row["cohort_size"] for row in weekly_rows),
            **{key: _aggregate(cells) for key, cells in measure_cells.items()},
            "weekly": curves["weekly"],
        }

        signup_month_expr = func.date_trunc("month", User.created_at).label("month")
        available_months = (
            await db.execute(
                select(signup_month_expr, func.count(User.id))
                .where(User.created_at >= now - timedelta(days=365))
                .group_by(signup_month_expr)
                .order_by(signup_month_expr)
            )
        ).all()
        available_signup_months = [
            {"month": _month_label(month), "users": int(count)}
            for month, count in available_months
            if month is not None and int(count) >= MIN_SEGMENT_SIZE
        ]

        return {
            "weeks": weeks,
            "signup_month": signup_month,
            "cohort": await cohort_context(db, include_internal=include_internal),
            "available_signup_months": available_signup_months,
            "cohorts": weekly_rows,
            "monthly": monthly_rows,
            "curves": curves,
            "overall": overall,
            "minimum_cohort_size": MIN_SEGMENT_SIZE,
            "hidden_weekly_cohorts": hidden_weekly,
            "hidden_monthly_cohorts": hidden_monthly,
            "activity_definition": (
                "Any first-party usage event, completed compile, optimization, or résumé edit/update."
            ),
            "period": {"start": user_start.isoformat(), "end": user_end.isoformat()},
            "generated_at": now.isoformat(),
        }

    async def feature_depth(
        self,
        db: AsyncSession,
        *,
        days: int = 30,
        plan: str | None = None,
        cohort: str | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        """Aggregate per-user feature frequency, depth, and breadth.

        Only counts leave the database: event metadata, document text, and
        per-user rows are never selected. Feature groups and filtered cohorts
        below ``MIN_SEGMENT_SIZE`` users are suppressed so a small group cannot
        be re-identified.
        """
        days = max(1, min(int(days), 365))
        plan = (plan or "").strip() or None
        cohort = (cohort or "").strip() or None
        cohort_bounds = _month_bounds(cohort) if cohort else None

        now = datetime.now(timezone.utc)
        today = now.date()
        start_day = today - timedelta(days=days - 1)
        start_at = datetime.combine(start_day, time.min, tzinfo=timezone.utc)
        end_at = datetime.combine(today + timedelta(days=1), time.min, tzinfo=timezone.utc)
        # events/week >= 5 is equivalent to events >= ceil(5 * days / 7).
        habitual_minimum_events = (5 * days + 6) // 7

        feature_expr = func.coalesce(
            UsageAnalytics.event_metadata["feature"].as_string(),
            UsageAnalytics.action,
        ).label("feature")
        conditions = [
            UsageAnalytics.created_at >= start_at,
            UsageAnalytics.created_at < end_at,
            UsageAnalytics.user_id.is_not(None),
        ]
        event_filter = exclude_internal_event(include_internal=include_internal)
        if event_filter is not None:
            conditions.append(event_filter)
        if plan:
            conditions.append(User.subscription_plan == plan)
        if cohort_bounds is not None:
            conditions.append(User.created_at >= cohort_bounds[0])
            conditions.append(User.created_at < cohort_bounds[1])

        rows = (
            await db.execute(
                select(
                    feature_expr,
                    UsageAnalytics.user_id.label("user_id"),
                    func.count(UsageAnalytics.id).label("events"),
                )
                .select_from(UsageAnalytics)
                .join(User, User.id == UsageAnalytics.user_id)
                .where(*conditions)
                .group_by(feature_expr, UsageAnalytics.user_id)
            )
        ).all()

        feature_counts: dict[str, dict[str, int]] = defaultdict(dict)
        user_features: dict[str, set[str]] = defaultdict(set)
        user_events: dict[str, int] = defaultdict(int)
        for row in rows:
            feature = str(row.feature or "unknown")
            user_id = str(row.user_id)
            count = int(row.events or 0)
            feature_counts[feature][user_id] = count
            user_features[user_id].add(feature)
            user_events[user_id] += count

        def _breadth(user_ids: Iterable[str]) -> dict[str, Any]:
            sizes = [len(user_features[user_id]) for user_id in user_ids]
            return {
                "average_features_per_user": round(sum(sizes) / len(sizes), 2) if sizes else 0.0,
                "median_features_per_user": _median([float(size) for size in sizes]),
                "distribution": [
                    {"key": "1", "label": "1", "users": sum(1 for size in sizes if size == 1)},
                    {"key": "2", "label": "2", "users": sum(1 for size in sizes if size == 2)},
                    {"key": "3", "label": "3", "users": sum(1 for size in sizes if size == 3)},
                    {"key": "4", "label": "4", "users": sum(1 for size in sizes if size == 4)},
                    {"key": "5+", "label": "5+", "users": sum(1 for size in sizes if size >= 5)},
                ],
            }

        def _empty_totals() -> dict[str, Any]:
            return {
                "users": 0,
                "events": 0,
                "features": 0,
                "median_events_per_user": None,
                "p95_events_per_user": None,
                "repeat_users": 0,
                "repeat_rate": 0.0,
                "habitual_users": 0,
                "habitual_rate": 0.0,
                "breadth": _breadth([]),
            }

        response: dict[str, Any] = {
            "days": days,
            "start_date": start_day.isoformat(),
            "end_date": today.isoformat(),
            "timezone": "UTC",
            "filters": {
                "days": days,
                "plan": plan,
                "cohort": cohort,
                "start_date": start_day.isoformat(),
                "end_date": today.isoformat(),
                "timezone": "UTC",
            },
            "cohort": await cohort_context(db, include_internal=include_internal),
            "minimum_group_size": MIN_SEGMENT_SIZE,
            "habitual_weekly_threshold": 5,
            "habitual_minimum_events": habitual_minimum_events,
            "habitual_definition": (
                "A user is habitual for a group when their events per week in the "
                "window is at least 5 (events * 7 / days >= 5)."
            ),
            "suppressed": False,
            "suppressed_features": 0,
            "truncated_features": 0,
            "totals": _empty_totals(),
            "features": [],
            "generated_at": now.isoformat(),
        }

        audience_users = len(user_events)
        if audience_users == 0:
            return response
        if audience_users < MIN_SEGMENT_SIZE:
            # A filtered cohort below the privacy floor returns no counts at all.
            response["suppressed"] = True
            response["suppressed_features"] = len(feature_counts)
            return response

        user_totals = list(user_events.values())
        repeat_users = sum(1 for count in user_totals if count >= 2)
        habitual_users = sum(1 for count in user_totals if count >= habitual_minimum_events)
        response["totals"] = {
            "users": audience_users,
            "events": sum(user_totals),
            "features": len(feature_counts),
            "median_events_per_user": _median([float(count) for count in user_totals]),
            "p95_events_per_user": _percentile(user_totals, 95),
            "repeat_users": repeat_users,
            "repeat_rate": _pct(repeat_users, audience_users),
            "habitual_users": habitual_users,
            "habitual_rate": _pct(habitual_users, audience_users),
            "breadth": _breadth(user_events.keys()),
        }

        features: list[dict[str, Any]] = []
        suppressed_features = 0
        for feature, counts_by_user in feature_counts.items():
            users = len(counts_by_user)
            if users < MIN_SEGMENT_SIZE:
                suppressed_features += 1
                continue
            counts = list(counts_by_user.values())
            feature_users = list(counts_by_user.keys())
            event_total = sum(counts)
            repeat = sum(1 for count in counts if count >= 2)
            habitual = sum(1 for count in counts if count >= habitual_minimum_events)
            sole_feature_users = sum(1 for user_id in feature_users if len(user_features[user_id]) == 1)
            breadth = _breadth(feature_users)
            buckets = []
            for key, low, high in (
                ("1", 1, 1),
                ("2-4", 2, 4),
                ("5-9", 5, 9),
                ("10+", 10, None),
            ):
                bucket_users = sum(
                    1 for count in counts if count >= low and (high is None or count <= high)
                )
                buckets.append(
                    {
                        "key": key,
                        "label": key,
                        "users": bucket_users,
                        "share": _pct(bucket_users, users),
                    }
                )
            features.append(
                {
                    "feature": feature,
                    "users": users,
                    "events": event_total,
                    "events_per_user": round(event_total / users, 2),
                    "median_events_per_user": _median([float(count) for count in counts]),
                    "p95_events_per_user": _percentile(counts, 95),
                    "repeat_users": repeat,
                    "repeat_rate": _pct(repeat, users),
                    "habitual_users": habitual,
                    "habitual_rate": _pct(habitual, users),
                    "buckets": buckets,
                    "breadth": {
                        "average_features_per_user": breadth["average_features_per_user"],
                        "median_features_per_user": breadth["median_features_per_user"],
                        "sole_feature_users": sole_feature_users,
                        "multi_feature_users": users - sole_feature_users,
                    },
                }
            )

        features.sort(key=lambda item: (-item["events"], item["feature"]))
        if len(features) > MAX_BREAKDOWN_GROUPS:
            response["truncated_features"] = len(features) - MAX_BREAKDOWN_GROUPS
            features = features[:MAX_BREAKDOWN_GROUPS]
        response["suppressed_features"] = suppressed_features
        response["features"] = features
        return response

    async def ai_cost(
        self,
        db: AsyncSession,
        *,
        days: int = 30,
        plan: str | None = None,
        feature: str | None = None,
        persona: str | None = None,
        invoice_total_minor: int | None = None,
        invoice_reference: str | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        from .admin_ai_cost_service import ai_cost_snapshot

        return await ai_cost_snapshot(
            db,
            days=days,
            plan=plan,
            feature=feature,
            persona=persona,
            invoice_total_minor=invoice_total_minor,
            invoice_reference=invoice_reference,
            include_internal=include_internal,
        )

    async def ai_usage(
        self,
        db: AsyncSession,
        *,
        days: int = 30,
        plan: str | None = None,
        feature: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        persona: str | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        from .admin_ai_usage_service import ai_usage_snapshot

        return await ai_usage_snapshot(
            db,
            days=days,
            plan=plan,
            feature=feature,
            provider=provider,
            model=model,
            persona=persona,
            include_internal=include_internal,
        )

    async def timeseries(
        self,
        db: AsyncSession,
        *,
        days: int = 30,
        metric: str = "events",
        dimension: str | None = None,
        value: str | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        days = max(1, min(int(days), 365))
        if metric not in TIMESERIES_METRICS:
            raise ValueError(f"Unsupported metric {metric!r}")
        if dimension is not None and dimension not in TIMESERIES_DIMENSIONS:
            raise ValueError(f"Unsupported dimension {dimension!r}")
        if dimension == "feature" and metric != "events":
            raise ValueError("Feature filters are only supported for the events metric")
        if dimension is None:
            value = None
        if value is not None:
            value = value.strip() or None
        if dimension == "signup_cohort" and value:
            _month_bounds(value)

        now = datetime.now(timezone.utc)
        today = now.date()
        start_day = today - timedelta(days=days - 1)
        start_at = datetime.combine(start_day, time.min, tzinfo=timezone.utc)
        end_at = datetime.combine(today + timedelta(days=1), time.min, tzinfo=timezone.utc)
        zero_value: int | float = 0.0 if metric == "revenue" else 0

        cache_payload = {
            "days": days,
            "metric": metric,
            "dimension": dimension,
            "value": value,
            "include_internal": bool(include_internal),
            "start": start_day.isoformat(),
            "end": today.isoformat(),
        }
        cache_key = (
            "admin:analytics:timeseries:v3:"
            + hashlib.sha256(json.dumps(cache_payload, sort_keys=True).encode("utf-8")).hexdigest()
        )
        cached = await _cache_get(cache_key)
        if cached is not None:
            return cached

        cohort = await cohort_context(db, include_internal=include_internal)
        event_internal_filter = exclude_internal_event(
            include_internal=include_internal
        )
        user_internal_filter = exclude_internal_user(
            User.id, include_internal=include_internal
        )
        compilation_internal_filter = exclude_internal_user(
            Compilation.user_id, include_internal=include_internal
        )
        optimization_internal_filter = exclude_internal_user(
            Optimization.user_id, include_internal=include_internal
        )
        payment_internal_filter = exclude_internal_user(
            Payment.user_id, include_internal=include_internal
        )

        def _points() -> list[dict[str, Any]]:
            return [
                {"date": (start_day + timedelta(days=offset)).isoformat(), "value": zero_value}
                for offset in range(days)
            ]

        def _response(
            *,
            points: list[dict[str, Any]],
            breakdown: list[dict[str, Any]],
            total: int | float,
            suppressed: bool = False,
            suppressed_groups: int = 0,
        ) -> dict[str, Any]:
            return {
                "metric": metric,
                "dimension": dimension,
                "value": value,
                "days": days,
                "start_date": start_day.isoformat(),
                "end_date": today.isoformat(),
                "points": points,
                "breakdown": breakdown,
                "total": total,
                "suppressed": suppressed,
                "suppressed_groups": suppressed_groups,
                "cohort": cohort,
                "minimum_group_size": MIN_SEGMENT_SIZE,
                "filters": {
                    "days": days,
                    "metric": metric,
                    "dimension": dimension,
                    "value": value,
                    "start_date": start_day.isoformat(),
                    "end_date": today.isoformat(),
                    "timezone": "UTC",
                },
                "generated_at": now.isoformat(),
            }

        provider_ids: list[str] | None = None
        cohort_bounds: tuple[datetime, datetime] | None = None
        if dimension and value:
            if dimension == "plan":
                audience_conditions = [User.subscription_plan == value]
                if user_internal_filter is not None:
                    audience_conditions.append(user_internal_filter)
                audience_count = (
                    await db.execute(
                        select(func.count(User.id)).where(*audience_conditions)
                    )
                ).scalar_one()
            elif dimension == "provider":
                provider_ids = await _provider_user_ids(db, value)
                if user_internal_filter is not None and provider_ids:
                    provider_ids = list(
                        await db.scalars(
                            select(User.id).where(
                                User.id.in_(provider_ids), user_internal_filter
                            )
                        )
                    )
                audience_count = len(provider_ids)
            elif dimension == "signup_cohort":
                cohort_bounds = _month_bounds(value)
                audience_conditions = [
                    User.created_at >= cohort_bounds[0],
                    User.created_at < cohort_bounds[1],
                ]
                if user_internal_filter is not None:
                    audience_conditions.append(user_internal_filter)
                audience_count = (
                    await db.execute(
                        select(func.count(User.id)).where(*audience_conditions)
                    )
                ).scalar_one()
            else:
                audience_conditions = [
                    UsageAnalytics.action == value,
                    UsageAnalytics.user_id.is_not(None),
                    UsageAnalytics.created_at >= start_at,
                    UsageAnalytics.created_at < end_at,
                ]
                if event_internal_filter is not None:
                    audience_conditions.append(event_internal_filter)
                audience_count = (
                    await db.execute(
                        select(func.count(func.distinct(UsageAnalytics.user_id))).where(
                            *audience_conditions
                        )
                    )
                ).scalar_one()
            if int(audience_count) == 0:
                response = _response(points=_points(), breakdown=[], total=zero_value)
                await _cache_set(cache_key, response)
                return response
            if int(audience_count) < MIN_SEGMENT_SIZE:
                response = _response(
                    points=_points(),
                    breakdown=[],
                    total=zero_value,
                    suppressed=True,
                    suppressed_groups=1,
                )
                await _cache_set(cache_key, response)
                return response

        def _audience_condition(column):
            if dimension == "provider" and provider_ids is not None:
                return column.in_(provider_ids)
            if dimension == "signup_cohort" and cohort_bounds is not None:
                return column.in_(
                    select(User.id).where(
                        User.created_at >= cohort_bounds[0],
                        User.created_at < cohort_bounds[1],
                    )
                )
            if dimension == "plan" and value:
                return column.in_(select(User.id).where(User.subscription_plan == value))
            return None

        user_filters = [User.created_at >= start_at, User.created_at < end_at]
        if user_internal_filter is not None:
            user_filters.append(user_internal_filter)
        if dimension == "plan" and value:
            user_filters.append(User.subscription_plan == value)
        elif dimension == "provider" and provider_ids is not None:
            user_filters.append(User.id.in_(provider_ids))
        elif dimension == "signup_cohort" and cohort_bounds is not None:
            user_filters.extend(
                [User.created_at >= cohort_bounds[0], User.created_at < cohort_bounds[1]]
            )

        if metric == "new_users":
            time_col = User.created_at
            metric_col = func.count(User.id)
            series_filters = list(user_filters)
        elif metric == "active_users":
            time_col = UsageAnalytics.created_at
            metric_col = func.count(func.distinct(UsageAnalytics.user_id))
            series_filters = [
                UsageAnalytics.created_at >= start_at,
                UsageAnalytics.created_at < end_at,
                UsageAnalytics.user_id.is_not(None),
            ]
            if event_internal_filter is not None:
                series_filters.append(event_internal_filter)
            audience = _audience_condition(UsageAnalytics.user_id)
            if audience is not None:
                series_filters.append(audience)
        elif metric == "events":
            time_col = UsageAnalytics.created_at
            metric_col = func.count(UsageAnalytics.id)
            series_filters = [
                UsageAnalytics.created_at >= start_at,
                UsageAnalytics.created_at < end_at,
            ]
            if event_internal_filter is not None:
                series_filters.append(event_internal_filter)
            if dimension == "feature" and value:
                series_filters.append(UsageAnalytics.action == value)
            audience = _audience_condition(UsageAnalytics.user_id)
            if audience is not None:
                series_filters.append(audience)
        elif metric == "compilations":
            time_col = Compilation.created_at
            metric_col = func.count(Compilation.id)
            series_filters = [
                Compilation.created_at >= start_at,
                Compilation.created_at < end_at,
                Compilation.status == "completed",
            ]
            if compilation_internal_filter is not None:
                series_filters.append(compilation_internal_filter)
            audience = _audience_condition(Compilation.user_id)
            if audience is not None:
                series_filters.append(audience)
        elif metric == "optimizations":
            time_col = Optimization.created_at
            metric_col = func.count(Optimization.id)
            series_filters = [
                Optimization.created_at >= start_at,
                Optimization.created_at < end_at,
            ]
            if optimization_internal_filter is not None:
                series_filters.append(optimization_internal_filter)
            audience = _audience_condition(Optimization.user_id)
            if audience is not None:
                series_filters.append(audience)
        else:
            time_col = Payment.created_at
            metric_col = func.coalesce(func.sum(Payment.amount), 0)
            series_filters = [
                Payment.created_at >= start_at,
                Payment.created_at < end_at,
                Payment.currency == "INR",
                Payment.status.in_(("paid", "partially_refunded", "captured", "refunded")),
            ]
            if payment_internal_filter is not None:
                series_filters.append(payment_internal_filter)
            audience = _audience_condition(Payment.user_id)
            if audience is not None:
                series_filters.append(audience)

        day_expr = func.date_trunc("day", time_col).label("day")
        rows = (
            await db.execute(
                select(day_expr, metric_col.label("value"))
                .where(*series_filters)
                .group_by(day_expr)
                .order_by(day_expr)
            )
        ).all()
        series: dict[date, int | float] = {}
        for row in rows:
            row_day = _day(row.day)
            if row_day is None:
                continue
            raw = int(row.value or 0)
            series[row_day] = round(raw / 100, 2) if metric == "revenue" else raw

        points = []
        for offset in range(days):
            point_day = start_day + timedelta(days=offset)
            points.append({"date": point_day.isoformat(), "value": series.get(point_day, zero_value)})

        if metric == "active_users":
            total = int(
                (
                    await db.execute(
                        select(func.count(func.distinct(UsageAnalytics.user_id))).where(*series_filters)
                    )
                ).scalar_one()
                or 0
            )
        else:
            total = round(sum(point["value"] for point in points), 2) if metric == "revenue" else sum(
                point["value"] for point in points
            )

        breakdown: list[dict[str, Any]] = []
        suppressed_groups = 0

        def _append_group(label: str, amount: int | float, users: int) -> None:
            nonlocal suppressed_groups
            if users < MIN_SEGMENT_SIZE:
                suppressed_groups += 1
                return
            normalized = round(amount / 100, 2) if metric == "revenue" else amount
            breakdown.append({"label": label, "value": normalized, "users": users})

        if dimension in {"plan", "signup_cohort"}:
            if metric == "new_users":
                label_expr = (
                    User.subscription_plan
                    if dimension == "plan"
                    else func.date_trunc("month", User.created_at)
                )
                group_rows = (
                    await db.execute(
                        select(label_expr, func.count(User.id))
                        .select_from(User)
                        .where(*user_filters)
                        .group_by(label_expr)
                    )
                ).all()
                for label, amount in group_rows:
                    value_int = int(amount or 0)
                    if dimension == "plan":
                        normalized_label = label or "free"
                    else:
                        normalized_label = _month_label(label) if label is not None else "unknown"
                    _append_group(normalized_label, value_int, value_int)
            else:
                if metric == "active_users":
                    label_expr = (
                        User.subscription_plan
                        if dimension == "plan"
                        else func.date_trunc("month", User.created_at)
                    )
                    metric_expr = func.count(func.distinct(UsageAnalytics.user_id))
                    user_column = UsageAnalytics.user_id
                    breakdown_model = UsageAnalytics
                elif metric == "events":
                    label_expr = (
                        User.subscription_plan
                        if dimension == "plan"
                        else func.date_trunc("month", User.created_at)
                    )
                    metric_expr = func.count(UsageAnalytics.id)
                    user_column = UsageAnalytics.user_id
                    breakdown_model = UsageAnalytics
                elif metric == "compilations":
                    label_expr = (
                        User.subscription_plan
                        if dimension == "plan"
                        else func.date_trunc("month", User.created_at)
                    )
                    metric_expr = func.count(Compilation.id)
                    user_column = Compilation.user_id
                    breakdown_model = Compilation
                elif metric == "optimizations":
                    label_expr = (
                        User.subscription_plan
                        if dimension == "plan"
                        else func.date_trunc("month", User.created_at)
                    )
                    metric_expr = func.count(Optimization.id)
                    user_column = Optimization.user_id
                    breakdown_model = Optimization
                else:
                    label_expr = (
                        User.subscription_plan
                        if dimension == "plan"
                        else func.date_trunc("month", User.created_at)
                    )
                    metric_expr = func.coalesce(func.sum(Payment.amount), 0)
                    user_column = Payment.user_id
                    breakdown_model = Payment
                group_rows = (
                    await db.execute(
                        select(
                            label_expr,
                            metric_expr,
                            func.count(func.distinct(user_column)),
                        )
                        .select_from(breakdown_model)
                        .join(User, User.id == user_column)
                        .where(*series_filters)
                        .group_by(label_expr)
                    )
                ).all()
                for label, amount, users in group_rows:
                    if dimension == "plan":
                        normalized_label = label or "free"
                    else:
                        normalized_label = _month_label(label) if label is not None else "unknown"
                    _append_group(normalized_label, int(amount or 0), int(users or 0))
        elif dimension == "provider":
            if metric == "new_users":
                user_rows = (await db.execute(select(User.id).where(*user_filters))).all()
                grouped_ids = [str(row[0]) for row in user_rows if row[0]]
                providers = await _provider_map(db, grouped_ids)
                counts: dict[str, int] = defaultdict(int)
                for user_id in grouped_ids:
                    counts[value or providers.get(user_id, "unknown")] += 1
                for label, amount in counts.items():
                    _append_group(label, amount, amount)
            else:
                if metric == "active_users":
                    metric_expr = func.count(func.distinct(UsageAnalytics.user_id))
                    user_column = UsageAnalytics.user_id
                elif metric == "events":
                    metric_expr = func.count(UsageAnalytics.id)
                    user_column = UsageAnalytics.user_id
                elif metric == "compilations":
                    metric_expr = func.count(Compilation.id)
                    user_column = Compilation.user_id
                elif metric == "optimizations":
                    metric_expr = func.count(Optimization.id)
                    user_column = Optimization.user_id
                else:
                    metric_expr = func.coalesce(func.sum(Payment.amount), 0)
                    user_column = Payment.user_id
                grouped = (
                    await db.execute(
                        select(user_column, metric_expr)
                        .where(*series_filters)
                        .group_by(user_column)
                    )
                ).all()
                grouped_ids = [str(user_id) for user_id, _amount in grouped if user_id]
                providers = await _provider_map(db, grouped_ids)
                values: dict[str, int] = defaultdict(int)
                users: dict[str, int] = defaultdict(int)
                for user_id, amount in grouped:
                    if not user_id:
                        continue
                    label = value or providers.get(str(user_id), "unknown")
                    values[label] += int(amount or 0)
                    users[label] += 1
                for label, amount in values.items():
                    _append_group(label, amount, users[label])
        elif dimension == "feature" and metric == "events":
            group_rows = (
                await db.execute(
                    select(
                        UsageAnalytics.action,
                        func.count(UsageAnalytics.id),
                        func.count(func.distinct(UsageAnalytics.user_id)),
                    )
                    .where(*series_filters)
                    .group_by(UsageAnalytics.action)
                )
            ).all()
            for label, amount, users in group_rows:
                _append_group(str(label), int(amount or 0), int(users or 0))

        breakdown.sort(key=lambda item: (-item["value"], item["label"]))
        response = _response(
            points=points,
            breakdown=breakdown[:MAX_BREAKDOWN_GROUPS],
            total=total,
            suppressed_groups=suppressed_groups,
        )
        await _cache_set(cache_key, response)
        return response


admin_growth_service = AdminGrowthService()
