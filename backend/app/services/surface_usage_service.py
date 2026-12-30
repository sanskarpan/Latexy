"""Admin aggregate usage snapshot for public API, browser extension and TUI (#2083).

Only aggregate rows leave this module. The service reads the daily aggregate
table written by ``SurfaceUsageMiddleware`` plus current developer-key metadata.
It never selects key hashes/prefixes, request bodies, IP addresses, user agents,
device identifiers or raw user ids, and never fabricates pre-instrumentation
history.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import PLAN_FAMILY_ALIASES
from ..core.surface_context import SURFACES
from ..database import models
from .analytics_definitions import (
    MAX_REPORT_DAYS,
    cohort_context,
    exclude_internal_user,
    utc_day_window,
)

User = models.User
Subscription = models.Subscription
DeveloperAPIKey = models.DeveloperAPIKey
SurfaceUsageDaily = models.SurfaceUsageDaily

MIN_COHORT_SIZE = 5
MAX_BY_ROUTE = 50
SUBSCRIPTION_STATUSES = ("active", "trialing", "past_due", "cancel_scheduled")
SURFACE_LABELS = {
    "public_api": "Public API",
    "browser_extension": "Browser extension",
    "tui": "TUI",
}
_SURFACE_ORDER = {surface: index for index, surface in enumerate(SURFACES)}


def _split_csv(value: str | None) -> list[str]:
    if value is None:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _plan_values(selected_plans: list[str]) -> list[str]:
    values: set[str] = set()
    for selected in selected_plans:
        normalized = selected.strip().lower()
        if not normalized:
            continue
        if normalized in PLAN_FAMILY_ALIASES.values():
            values.add(normalized)
            values.update(
                alias for alias, family in PLAN_FAMILY_ALIASES.items() if family == normalized
            )
        else:
            values.add(normalized)
    return sorted(values)


def _pct(numerator: int, denominator: int) -> float:
    return round((numerator / denominator) * 100, 2) if denominator else 0.0


def _empty_suppressed_row(surface: str) -> dict[str, Any]:
    return {
        "surface": surface,
        "label": SURFACE_LABELS.get(surface, surface),
        "suppressed": True,
        "active_users": None,
        "active_accounts_clients": None,
        "active_keys": None,
        "enabled_keys": None,
        "requests": None,
        "requests_2xx": None,
        "requests_3xx": None,
        "requests_4xx": None,
        "requests_5xx": None,
        "errors": None,
        "error_rate": None,
        "quota_units": None,
        "metered_requests": None,
        "last_activity": None,
        "by_route": [],
    }


def _empty_zero_row(surface: str) -> dict[str, Any]:
    return {
        "surface": surface,
        "label": SURFACE_LABELS.get(surface, surface),
        "suppressed": False,
        "active_users": 0,
        "active_accounts_clients": 0,
        "active_keys": 0,
        "enabled_keys": 0,
        "requests": 0,
        "requests_2xx": 0,
        "requests_3xx": 0,
        "requests_4xx": 0,
        "requests_5xx": 0,
        "errors": 0,
        "error_rate": 0.0,
        "quota_units": 0,
        "metered_requests": 0,
        "last_activity": None,
        "by_route": [],
    }


class SurfaceUsageService:
    async def admin_snapshot(
        self,
        db: AsyncSession,
        *,
        days: int = 30,
        surface: str | None = None,
        plan: str | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        """Return aggregate surface usage with reconciliation and limitations."""
        days = max(1, min(int(days or 30), MAX_REPORT_DAYS))
        selected_surface = (surface or "").strip().lower() or None
        if selected_surface is not None and selected_surface not in SURFACES:
            raise ValueError("surface must be public_api, browser_extension or tui")
        selected_plans = sorted(
            {item.strip().lower() for item in _split_csv(plan) if item.strip()}
        )
        if len(selected_plans) > 25:
            raise ValueError("at most 25 plans can be selected")

        start_day, end_day, start_at, end_at, range_days = utc_day_window(days)
        now = datetime.now(timezone.utc)

        latest_subscription = (
            select(Subscription.user_id, Subscription.plan_id)
            .where(Subscription.status.in_(SUBSCRIPTION_STATUSES))
            .distinct(Subscription.user_id)
            .order_by(
                Subscription.user_id,
                Subscription.current_period_end.desc().nulls_last(),
                Subscription.created_at.desc(),
            )
            .subquery("surface_latest_subscription")
        )
        plan_expr = func.lower(
            func.coalesce(
                latest_subscription.c.plan_id,
                User.subscription_plan,
                "free",
            )
        )

        user_conditions: list[Any] = []
        internal_filter = exclude_internal_user(User.id, include_internal=include_internal)
        if internal_filter is not None:
            user_conditions.append(internal_filter)
        if selected_plans:
            values = _plan_values(selected_plans)
            if values:
                user_conditions.append(plan_expr.in_(values))

        daily_conditions: list[Any] = [
            SurfaceUsageDaily.day >= start_day,
            SurfaceUsageDaily.day <= end_day,
        ]
        if selected_surface is not None:
            daily_conditions.append(SurfaceUsageDaily.surface == selected_surface)

        status_totals = (
            await db.execute(
                select(
                    SurfaceUsageDaily.surface.label("surface"),
                    SurfaceUsageDaily.status_class.label("status_class"),
                    func.coalesce(func.sum(SurfaceUsageDaily.requests), 0).label("requests"),
                    func.coalesce(func.sum(SurfaceUsageDaily.quota_units), 0).label("quota_units"),
                    func.coalesce(func.sum(SurfaceUsageDaily.metered_requests), 0).label(
                        "metered_requests"
                    ),
                    func.max(SurfaceUsageDaily.last_request_at).label("last_activity"),
                )
                .select_from(SurfaceUsageDaily)
                .join(User, User.id == SurfaceUsageDaily.user_id)
                .outerjoin(
                    latest_subscription,
                    latest_subscription.c.user_id == SurfaceUsageDaily.user_id,
                )
                .where(*daily_conditions, *user_conditions)
                .group_by(SurfaceUsageDaily.surface, SurfaceUsageDaily.status_class)
            )
        ).all()

        active_user_rows = (
            await db.execute(
                select(
                    SurfaceUsageDaily.surface.label("surface"),
                    func.count(func.distinct(SurfaceUsageDaily.user_id)).label("active_users"),
                )
                .select_from(SurfaceUsageDaily)
                .join(User, User.id == SurfaceUsageDaily.user_id)
                .outerjoin(
                    latest_subscription,
                    latest_subscription.c.user_id == SurfaceUsageDaily.user_id,
                )
                .where(*daily_conditions, *user_conditions)
                .group_by(SurfaceUsageDaily.surface)
            )
        ).all()

        route_rows = (
            await db.execute(
                select(
                    SurfaceUsageDaily.surface.label("surface"),
                    SurfaceUsageDaily.route.label("route"),
                    func.count(func.distinct(SurfaceUsageDaily.user_id)).label("active_users"),
                    func.coalesce(func.sum(SurfaceUsageDaily.requests), 0).label("requests"),
                    func.coalesce(func.sum(SurfaceUsageDaily.quota_units), 0).label("quota_units"),
                    func.coalesce(func.sum(SurfaceUsageDaily.metered_requests), 0).label(
                        "metered_requests"
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (SurfaceUsageDaily.status_class == "2xx", SurfaceUsageDaily.requests),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("requests_2xx"),
                    func.coalesce(
                        func.sum(
                            case(
                                (SurfaceUsageDaily.status_class == "3xx", SurfaceUsageDaily.requests),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("requests_3xx"),
                    func.coalesce(
                        func.sum(
                            case(
                                (SurfaceUsageDaily.status_class == "4xx", SurfaceUsageDaily.requests),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("requests_4xx"),
                    func.coalesce(
                        func.sum(
                            case(
                                (SurfaceUsageDaily.status_class == "5xx", SurfaceUsageDaily.requests),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("requests_5xx"),
                    func.max(SurfaceUsageDaily.last_request_at).label("last_activity"),
                )
                .select_from(SurfaceUsageDaily)
                .join(User, User.id == SurfaceUsageDaily.user_id)
                .outerjoin(
                    latest_subscription,
                    latest_subscription.c.user_id == SurfaceUsageDaily.user_id,
                )
                .where(*daily_conditions, *user_conditions)
                .group_by(SurfaceUsageDaily.surface, SurfaceUsageDaily.route)
                .order_by(
                    SurfaceUsageDaily.surface,
                    func.sum(SurfaceUsageDaily.requests).desc(),
                    SurfaceUsageDaily.route,
                )
            )
        ).all()

        key_row = (
            await db.execute(
                select(
                    func.count(DeveloperAPIKey.id).label("total_keys"),
                    func.coalesce(
                        func.sum(
                            case((DeveloperAPIKey.is_active.is_(True), 1), else_=0)
                        ),
                        0,
                    ).label("enabled_keys"),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    (DeveloperAPIKey.is_active.is_(True))
                                    & (DeveloperAPIKey.last_used_at >= start_at)
                                    & (DeveloperAPIKey.last_used_at < end_at),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ).label("active_keys"),
                    func.coalesce(
                        func.sum(func.coalesce(DeveloperAPIKey.request_count, 0)), 0
                    ).label("lifetime_request_count"),
                )
                .select_from(DeveloperAPIKey)
                .join(User, User.id == DeveloperAPIKey.user_id)
                .outerjoin(
                    latest_subscription,
                    latest_subscription.c.user_id == DeveloperAPIKey.user_id,
                )
                .where(*user_conditions)
            )
        ).one()

        by_surface_totals: dict[str, dict[str, Any]] = {}
        for row in status_totals:
            bucket = by_surface_totals.setdefault(
                str(row.surface),
                {
                    "requests": 0,
                    "quota_units": 0,
                    "metered_requests": 0,
                    "last_activity": None,
                    "requests_2xx": 0,
                    "requests_3xx": 0,
                    "requests_4xx": 0,
                    "requests_5xx": 0,
                },
            )
            requests = int(row.requests or 0)
            bucket["requests"] += requests
            bucket["quota_units"] += int(row.quota_units or 0)
            bucket["metered_requests"] += int(row.metered_requests or 0)
            bucket[f"requests_{row.status_class}"] = (
                bucket.get(f"requests_{row.status_class}", 0) + requests
            )
            if row.last_activity is not None and (
                bucket["last_activity"] is None or row.last_activity > bucket["last_activity"]
            ):
                bucket["last_activity"] = row.last_activity

        active_users_by_surface = {
            str(row.surface): int(row.active_users or 0) for row in active_user_rows
        }
        route_rows_by_surface: dict[str, list[dict[str, Any]]] = {}
        for row in route_rows:
            rows = route_rows_by_surface.setdefault(str(row.surface), [])
            if len(rows) >= MAX_BY_ROUTE:
                continue
            requests = int(row.requests or 0)
            errors = int(row.requests_4xx or 0) + int(row.requests_5xx or 0)
            rows.append(
                {
                    "route": str(row.route),
                    "active_users": int(row.active_users or 0),
                    "requests": requests,
                    "requests_2xx": int(row.requests_2xx or 0),
                    "requests_3xx": int(row.requests_3xx or 0),
                    "requests_4xx": int(row.requests_4xx or 0),
                    "requests_5xx": int(row.requests_5xx or 0),
                    "errors": errors,
                    "error_rate": _pct(errors, requests),
                    "quota_units": int(row.quota_units or 0),
                    "metered_requests": int(row.metered_requests or 0),
                    "last_activity": (
                        row.last_activity.isoformat() if row.last_activity else None
                    ),
                }
            )

        reconciliation_public_requests = int(
            (by_surface_totals.get("public_api") or {}).get("requests", 0)
        )
        reconciliation_public_active_users = active_users_by_surface.get("public_api", 0)
        if selected_surface is not None and selected_surface != "public_api":
            public_row = (
                await db.execute(
                    select(
                        func.coalesce(func.sum(SurfaceUsageDaily.requests), 0),
                        func.count(func.distinct(SurfaceUsageDaily.user_id)),
                    )
                    .select_from(SurfaceUsageDaily)
                    .join(User, User.id == SurfaceUsageDaily.user_id)
                    .outerjoin(
                        latest_subscription,
                        latest_subscription.c.user_id == SurfaceUsageDaily.user_id,
                    )
                    .where(
                        SurfaceUsageDaily.day >= start_day,
                        SurfaceUsageDaily.day <= end_day,
                        SurfaceUsageDaily.surface == "public_api",
                        *user_conditions,
                    )
                )
            ).one()
            reconciliation_public_requests = int(public_row[0] or 0)
            reconciliation_public_active_users = int(public_row[1] or 0)

        target_surfaces = [selected_surface] if selected_surface else list(SURFACES)
        surfaces_payload: list[dict[str, Any]] = []
        surface_lookup: dict[str, dict[str, Any]] = {}
        public_suppressed = (
            0 < reconciliation_public_active_users < MIN_COHORT_SIZE
            and reconciliation_public_requests > 0
        )
        public_requests: int | None = reconciliation_public_requests
        for surface_key in sorted(target_surfaces, key=lambda key: _SURFACE_ORDER[key]):
            active_users = active_users_by_surface.get(surface_key, 0)
            totals = by_surface_totals.get(surface_key)
            has_usage = bool(totals and int(totals["requests"] or 0) > 0)
            if not has_usage and active_users == 0:
                row = _empty_zero_row(surface_key)
            elif 0 < active_users < MIN_COHORT_SIZE:
                row = _empty_suppressed_row(surface_key)
            else:
                requests = int(totals["requests"]) if totals else 0
                errors = (
                    int(totals["requests_4xx"]) + int(totals["requests_5xx"])
                    if totals
                    else 0
                )
                active_keys = int(key_row.active_keys or 0)
                enabled_keys = int(key_row.enabled_keys or 0)
                if surface_key != "public_api":
                    active_keys = 0
                    enabled_keys = 0
                row = {
                    "surface": surface_key,
                    "label": SURFACE_LABELS.get(surface_key, surface_key),
                    "suppressed": False,
                    "active_users": active_users,
                    "active_accounts_clients": active_users,
                    "active_keys": active_keys,
                    "enabled_keys": enabled_keys,
                    "requests": requests,
                    "requests_2xx": int(totals["requests_2xx"]) if totals else 0,
                    "requests_3xx": int(totals["requests_3xx"]) if totals else 0,
                    "requests_4xx": int(totals["requests_4xx"]) if totals else 0,
                    "requests_5xx": int(totals["requests_5xx"]) if totals else 0,
                    "errors": errors,
                    "error_rate": _pct(errors, requests),
                    "quota_units": int(totals["quota_units"]) if totals else 0,
                    "metered_requests": int(totals["metered_requests"]) if totals else 0,
                    "last_activity": (
                        totals["last_activity"].isoformat()
                        if totals and totals["last_activity"]
                        else None
                    ),
                    "by_route": route_rows_by_surface.get(surface_key, []),
                }
            if surface_key == "public_api":
                public_requests = row["requests"]
            surfaces_payload.append(row)
            surface_lookup[surface_key] = row

        lifetime_request_count = int(key_row.lifetime_request_count or 0)
        if public_suppressed or public_requests is None:
            reconciliation = {
                "source": "developer_api_keys.request_count vs surface_usage_daily public_api requests",
                "suppressed": True,
                "lifetime_authorization_successes": None,
                "request_count_lifetime": None,
                "surface_requests": None,
                "surface_requests_in_range": None,
                "unattributed_lifetime_requests": None,
                "difference": None,
                "instrumented": True,
                "history_complete": False,
                "backfilled": False,
                "note": (
                    "Surface rows begin at middleware instrumentation; earlier authorization "
                    "successes exist only in developer_api_keys.request_count and are not "
                    "fabricated or backfilled. The public API cohort is below the suppression floor."
                ),
            }
        else:
            unattributed = max(0, lifetime_request_count - public_requests)
            reconciliation = {
                "source": "developer_api_keys.request_count vs surface_usage_daily public_api requests",
                "suppressed": False,
                "lifetime_authorization_successes": lifetime_request_count,
                "request_count_lifetime": lifetime_request_count,
                "surface_requests": public_requests,
                "surface_requests_in_range": public_requests,
                "unattributed_lifetime_requests": unattributed,
                "difference": unattributed,
                "instrumented": True,
                "history_complete": False,
                "backfilled": False,
                "note": (
                    "Surface rows begin at middleware instrumentation; earlier authorization "
                    "successes exist only in developer_api_keys.request_count and are not "
                    "fabricated or backfilled."
                ),
            }

        return {
            "days": range_days,
            "start_date": start_day.isoformat(),
            "end_date": end_day.isoformat(),
            "timezone": "UTC",
            "date_range": {
                "start": start_at.isoformat(),
                "end": end_at.isoformat(),
                "days": range_days,
                "timezone": "UTC",
            },
            "filters": {
                "days": range_days,
                "surface": selected_surface,
                "plan": selected_plans or None,
                "include_internal": bool(include_internal),
                "timezone": "UTC",
            },
            "cohort": await cohort_context(db, include_internal=include_internal),
            "minimum_cohort_size": MIN_COHORT_SIZE,
            "surfaces": surfaces_payload,
            "by_surface": surface_lookup,
            "public_api_reconciliation": reconciliation,
            "reconciliation": reconciliation,
            "definitions": {
                "requests": "Authenticated surface requests with a bounded HTTP status class.",
                "active_users": "Distinct authenticated accounts with at least one recorded request in the selected window.",
                "active_accounts_clients": (
                    "Distinct authenticated accounts active on the TUI or browser extension. "
                    "No device identifier is stored, so clients are not distinguished from accounts."
                ),
                "active_keys": "Enabled developer API keys with last_used_at in the selected window.",
                "enabled_keys": "Developer API keys currently enabled for the filtered accounts.",
                "error_rate": "(4xx + 5xx) / requests * 100, rounded to two decimals.",
                "quota_units": (
                    "Allowed quota units consumed through entitlement_service.consume_quota."
                ),
                "metered_requests": (
                    "Metered public API authorization successes counted by developer_key_service.touch_usage."
                ),
                "reconciliation": (
                    "developer_api_keys.request_count is a lifetime authorization-success counter; "
                    "surface requests begin at instrumentation and are not backfilled."
                ),
                "privacy": (
                    "Aggregate counts only. Surfaces with 1-4 active users are suppressed. "
                    "No key hashes/prefixes, tokens, user ids, bodies, IP addresses, user agents "
                    "or device identifiers are stored or returned."
                ),
            },
            "limitations": [
                "No pre-instrumentation history is fabricated or backfilled.",
                "Device identifiers are not collected; TUI/extension client counts are account counts.",
                "Public API lifetime request_count includes authorization successes before surface instrumentation.",
                "Surfaces with fewer than 5 active users in the window are suppressed.",
            ],
            "generated_at": now.isoformat(),
        }


surface_usage_service = SurfaceUsageService()


async def admin_snapshot(
    db: AsyncSession,
    *,
    days: int = 30,
    surface: str | None = None,
    plan: str | None = None,
    include_internal: bool = False,
) -> dict[str, Any]:
    """Module-level alias used by callers and tests."""
    return await surface_usage_service.admin_snapshot(
        db,
        days=days,
        surface=surface,
        plan=plan,
        include_internal=include_internal,
    )
