"""Admin-only cross-tenant overview and opt-in aggregate benchmark.

The overview is a bounded, paginated, set-based aggregate across tenants. It
never calls the per-tenant dashboard builder (which performs per-tenant queries
and invitation cache scans) and never returns custom domains, DNS/certificate
payloads, owner/member identities or document content.

The benchmark is read-only and includes only active tenants with an explicit
``tenant_benchmark_opt_ins.opted_in = true`` row. Missing rows (unknown) and
false rows are excluded fail-closed. Internal/test accounts are excluded from
all member/user metrics. Publication uses a minimum cohort of five tenants AND
five distinct accepted member users, both for the whole cohort and for every
``plan_id`` group. Suppressed cohorts/groups expose no metrics at all, and a
the combined naturally suppressed groups are below the floor, the smallest
remaining publishable groups are also hidden until the combined hidden cohorts
meet the five-tenant and five-distinct-user floor or no publishable group
remains, so totals cannot be differenced back to any hidden group.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.models import (
    Resume,
    Tenant,
    TenantBenchmarkOptIn,
    TenantDomainEvent,
    TenantMember,
    UsageAnalytics,
    User,
    Workspace,
    WorkspaceMember,
    WorkspaceResume,
)
from .tenant_domain_health_service import HISTORY_LIMIT, domain_health_payload
from .tenant_overview_service import (
    ACTIVE_MEMBERS_WINDOW_DAYS,
    MINIMUM_COHORT_SIZE,
)

MINIMUM_COHORT_TENANTS = MINIMUM_COHORT_SIZE
MINIMUM_COHORT_USERS = MINIMUM_COHORT_SIZE
MINIMUM_BENCHMARK_TENANTS = MINIMUM_COHORT_TENANTS
MINIMUM_BENCHMARK_USERS = MINIMUM_COHORT_USERS
BENCHMARK_GROUP_DIMENSION = "plan_id"
DEFAULT_OVERVIEW_LIMIT = 50
MAX_OVERVIEW_LIMIT = 200


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    normalized = _as_utc(value)
    return normalized.isoformat() if normalized is not None else None


def _utc_day_start(value) -> datetime:
    return datetime.combine(value, time.min, tzinfo=timezone.utc)


def _percentile(values: Sequence[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    if len(ordered) == 1:
        return round(ordered[0], 4)
    rank = (len(ordered) - 1) * (percentile / 100.0)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return round(ordered[lower], 4)
    fraction = rank - lower
    return round(
        ordered[lower] * (1.0 - fraction) + ordered[upper] * fraction,
        4,
    )


def _average(values: Iterable[float]) -> float:
    items = list(values)
    if not items:
        return 0.0
    return round(sum(items) / len(items), 4)


def _suppression_reason(tenant_count: int, distinct_user_count: int) -> str | None:
    below_tenants = tenant_count < MINIMUM_COHORT_TENANTS
    below_users = distinct_user_count < MINIMUM_COHORT_USERS
    if below_tenants and below_users:
        return "tenants_and_users_below_minimum"
    if below_tenants:
        return "tenants_below_minimum"
    if below_users:
        return "users_below_minimum"
    return None


def _workspace_metrics(
    tenant: Tenant,
    *,
    accepted_members: int,
    active_members: int,
    cohort_count: int,
    cohort_member_count: int,
    cohorts_with_submissions: int,
    submission_count: int,
    submitted: int,
    opened: int,
    downloaded: int,
    submitting_members: int,
    domain_health: Mapping[str, Any],
) -> dict[str, Any]:
    seat_limit = int(tenant.max_members or 0)
    seats_used = int(accepted_members)
    seats_available = max(0, seat_limit - seats_used)
    seat_utilization = (
        round(seats_used / seat_limit, 4) if seat_limit > 0 else 0.0
    )
    activation_rate = (
        min(1.0, round(submitting_members / accepted_members, 4))
        if accepted_members
        else 0.0
    )
    health = dict(domain_health)
    return {
        "accepted_members": int(accepted_members),
        "active_members": int(active_members),
        "active_members_window_days": ACTIVE_MEMBERS_WINDOW_DAYS,
        "cohort_count": int(cohort_count),
        "workspace_count": int(cohort_count),
        "cohort_member_count": int(cohort_member_count),
        "cohorts_with_submissions": int(cohorts_with_submissions),
        "submission_count": int(submission_count),
        "resume_count": int(submission_count),
        "seats_used": seats_used,
        "seat_limit": seat_limit,
        "seats_available": seats_available,
        "seat_utilization": seat_utilization,
        "activation": {
            "submitted": int(submitted),
            "opened": int(opened),
            "downloaded": int(downloaded),
            "submitting_members": int(submitting_members),
            "activation_rate": activation_rate,
        },
        "domain_health": {
            "status": health.get("status", "not_configured"),
            "verified": bool(health.get("verified", False)),
            "last_checked_at": health.get("last_checked_at"),
            "verified_at": health.get("verified_at"),
            "last_success_at": health.get("last_success_at"),
        },
    }


async def load_tenant_metrics_batch(
    db: AsyncSession,
    tenants: Sequence[Tenant],
    *,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute overview/benchmark metrics for a bounded set of tenants in batches."""
    if not tenants:
        return {}

    current = _as_utc(now) or datetime.now(timezone.utc)
    today = current.date()
    active_start = _utc_day_start(
        today - timedelta(days=ACTIVE_MEMBERS_WINDOW_DAYS - 1)
    )
    tenant_ids = [str(tenant.id) for tenant in tenants]

    accepted_rows = await db.execute(
        select(
            TenantMember.tenant_id,
            func.count(func.distinct(TenantMember.user_id)),
        )
        .select_from(TenantMember)
        .join(User, User.id == TenantMember.user_id)
        .where(
            TenantMember.tenant_id.in_(tenant_ids),
            User.is_test_account.is_(False),
        )
        .group_by(TenantMember.tenant_id)
    )
    accepted_counts = {
        str(tenant_id): int(count or 0) for tenant_id, count in accepted_rows.all()
    }

    active_rows = await db.execute(
        select(
            TenantMember.tenant_id,
            func.count(func.distinct(UsageAnalytics.user_id)),
        )
        .select_from(TenantMember)
        .join(UsageAnalytics, UsageAnalytics.user_id == TenantMember.user_id)
        .join(User, User.id == TenantMember.user_id)
        .where(
            TenantMember.tenant_id.in_(tenant_ids),
            User.is_test_account.is_(False),
            UsageAnalytics.is_test_event.is_(False),
            UsageAnalytics.user_id.is_not(None),
            UsageAnalytics.created_at >= active_start,
        )
        .group_by(TenantMember.tenant_id)
    )
    active_counts = {
        str(tenant_id): int(count or 0) for tenant_id, count in active_rows.all()
    }

    workspace_rows = await db.execute(
        select(Workspace.tenant_id, func.count())
        .where(Workspace.tenant_id.in_(tenant_ids))
        .group_by(Workspace.tenant_id)
    )
    cohort_counts = {
        str(tenant_id): int(count or 0) for tenant_id, count in workspace_rows.all()
    }

    workspace_member_rows = await db.execute(
        select(Workspace.tenant_id, func.count())
        .select_from(WorkspaceMember)
        .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(
            Workspace.tenant_id.in_(tenant_ids),
            User.is_test_account.is_(False),
        )
        .group_by(Workspace.tenant_id)
    )
    cohort_member_counts = {
        str(tenant_id): int(count or 0)
        for tenant_id, count in workspace_member_rows.all()
    }

    submission_rows = await db.execute(
        select(
            Workspace.tenant_id,
            func.count(WorkspaceResume.resume_id),
            func.count(WorkspaceResume.opened_at),
            func.count(WorkspaceResume.downloaded_at),
            func.count(func.distinct(WorkspaceResume.workspace_id)),
            func.count(func.distinct(Resume.user_id)),
        )
        .select_from(WorkspaceResume)
        .join(Workspace, Workspace.id == WorkspaceResume.workspace_id)
        .join(Resume, Resume.id == WorkspaceResume.resume_id)
        .join(User, User.id == Resume.user_id)
        .where(
            Workspace.tenant_id.in_(tenant_ids),
            User.is_test_account.is_(False),
        )
        .group_by(Workspace.tenant_id)
    )
    submission_stats = {
        str(tenant_id): (
            int(submitted or 0),
            int(opened or 0),
            int(downloaded or 0),
            int(cohorts_with_submissions or 0),
            int(submitting_members or 0),
        )
        for tenant_id, submitted, opened, downloaded, cohorts_with_submissions, submitting_members in submission_rows.all()
    }

    # Reuse the domain-health service's pure status/timestamp derivation while
    # bounding the event fetch to the same latest HISTORY_LIMIT rows per tenant.
    ranked_events = (
        select(
            TenantDomainEvent.id,
            TenantDomainEvent.tenant_id,
            TenantDomainEvent.domain,
            TenantDomainEvent.event_type,
            TenantDomainEvent.error_class,
            TenantDomainEvent.checked_at,
            func.row_number()
            .over(
                partition_by=TenantDomainEvent.tenant_id,
                order_by=(
                    TenantDomainEvent.checked_at.desc(),
                    TenantDomainEvent.id.desc(),
                ),
            )
            .label("row_number"),
        )
        .where(TenantDomainEvent.tenant_id.in_(tenant_ids))
        .subquery()
    )
    event_rows = await db.execute(
        select(
            ranked_events.c.id,
            ranked_events.c.tenant_id,
            ranked_events.c.domain,
            ranked_events.c.event_type,
            ranked_events.c.error_class,
            ranked_events.c.checked_at,
        )
        .where(ranked_events.c.row_number <= HISTORY_LIMIT)
        .order_by(
            ranked_events.c.tenant_id.asc(),
            ranked_events.c.checked_at.desc(),
            ranked_events.c.id.desc(),
        )
    )
    events_by_tenant: dict[str, list[SimpleNamespace]] = defaultdict(list)
    for row in event_rows.all():
        events_by_tenant[str(row.tenant_id)].append(
            SimpleNamespace(
                id=row.id,
                domain=row.domain,
                event_type=row.event_type,
                error_class=row.error_class,
                checked_at=row.checked_at,
            )
        )

    metrics: dict[str, dict[str, Any]] = {}
    for tenant in tenants:
        tenant_id = str(tenant.id)
        health = domain_health_payload(
            tenant,
            events_by_tenant.get(tenant_id, []),
            now=current,
        )
        submitted, opened, downloaded, cohorts_with_submissions, submitting_members = submission_stats.get(
            tenant_id, (0, 0, 0, 0, 0)
        )
        metrics[tenant_id] = _workspace_metrics(
            tenant,
            accepted_members=accepted_counts.get(tenant_id, 0),
            active_members=active_counts.get(tenant_id, 0),
            cohort_count=cohort_counts.get(tenant_id, 0),
            cohort_member_count=cohort_member_counts.get(tenant_id, 0),
            cohorts_with_submissions=cohorts_with_submissions,
            submission_count=submitted,
            submitted=submitted,
            opened=opened,
            downloaded=downloaded,
            submitting_members=submitting_members,
            domain_health={
                "status": health["status"],
                "verified": health["verified"],
                "last_checked_at": _iso(health["last_checked_at"]),
                "verified_at": _iso(health["verified_at"]),
                "last_success_at": _iso(health["last_success_at"]),
            },
        )
    return metrics


async def build_admin_tenant_overview(
    db: AsyncSession,
    *,
    limit: int = DEFAULT_OVERVIEW_LIMIT,
    offset: int = 0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return bounded, aggregate-only admin tenant overview rows."""
    current = _as_utc(now) or datetime.now(timezone.utc)
    bounded_limit = max(1, min(int(limit), MAX_OVERVIEW_LIMIT))
    bounded_offset = max(0, int(offset))
    total = int(await db.scalar(select(func.count()).select_from(Tenant)) or 0)
    tenant_rows = (
        await db.execute(
            select(Tenant)
            .order_by(Tenant.created_at.desc(), Tenant.id.asc())
            .offset(bounded_offset)
            .limit(bounded_limit)
        )
    ).scalars().all()
    metrics = await load_tenant_metrics_batch(db, tenant_rows, now=current)
    items = []
    for tenant in tenant_rows:
        item = metrics[str(tenant.id)]
        items.append(
            {
                "tenant_id": str(tenant.id),
                "slug": tenant.slug,
                "name": tenant.name,
                "plan_id": tenant.plan_id,
                "active": bool(tenant.active),
                **item,
            }
        )
    return {
        "generated_at": current.isoformat(),
        "items": items,
        "total": total,
        "limit": bounded_limit,
        "offset": bounded_offset,
        "has_more": bounded_offset + len(items) < total,
    }


def _aggregate_metrics(
    tenants: Sequence[Tenant],
    metrics_by_tenant: Mapping[str, Mapping[str, Any]],
    *,
    distinct_user_count: int,
) -> dict[str, Any]:
    tenant_metrics = [metrics_by_tenant[str(tenant.id)] for tenant in tenants]
    tenant_count = len(tenant_metrics)
    totals = {
        "seats_used": sum(int(item["seats_used"]) for item in tenant_metrics),
        "seat_limit": sum(int(item["seat_limit"]) for item in tenant_metrics),
        "seats_available": sum(int(item["seats_available"]) for item in tenant_metrics),
        "accepted_members": sum(int(item["accepted_members"]) for item in tenant_metrics),
        "active_members": sum(int(item["active_members"]) for item in tenant_metrics),
        "cohort_count": sum(int(item["cohort_count"]) for item in tenant_metrics),
        "cohort_member_count": sum(int(item["cohort_member_count"]) for item in tenant_metrics),
        "cohorts_with_submissions": sum(
            int(item["cohorts_with_submissions"]) for item in tenant_metrics
        ),
        "submission_count": sum(int(item["submission_count"]) for item in tenant_metrics),
        "submitted": sum(int(item["activation"]["submitted"]) for item in tenant_metrics),
        "opened": sum(int(item["activation"]["opened"]) for item in tenant_metrics),
        "downloaded": sum(int(item["activation"]["downloaded"]) for item in tenant_metrics),
        "submitting_members": sum(
            int(item["activation"]["submitting_members"]) for item in tenant_metrics
        ),
    }
    totals["resume_count"] = totals["submission_count"]
    seat_utilizations = [float(item["seat_utilization"]) for item in tenant_metrics]
    activation_rates = [
        float(item["activation"]["activation_rate"]) for item in tenant_metrics
    ]
    submission_counts = [float(item["submission_count"]) for item in tenant_metrics]
    accepted_members = [float(item["accepted_members"]) for item in tenant_metrics]
    averages = {
        "seats_used": _average(float(item["seats_used"]) for item in tenant_metrics),
        "seat_limit": _average(float(item["seat_limit"]) for item in tenant_metrics),
        "seats_available": _average(
            float(item["seats_available"]) for item in tenant_metrics
        ),
        "seat_utilization": _average(seat_utilizations),
        "accepted_members": _average(accepted_members),
        "active_members": _average(
            float(item["active_members"]) for item in tenant_metrics
        ),
        "cohort_count": _average(float(item["cohort_count"]) for item in tenant_metrics),
        "submission_count": _average(submission_counts),
        "activation_rate": _average(activation_rates),
    }
    seat_utilization_rate = (
        round(totals["seats_used"] / totals["seat_limit"], 4)
        if totals["seat_limit"] > 0
        else 0.0
    )
    activation_rate = (
        min(1.0, round(totals["submitting_members"] / totals["accepted_members"], 4))
        if totals["accepted_members"]
        else 0.0
    )
    return {
        "tenant_count": tenant_count,
        "distinct_user_count": int(distinct_user_count),
        "totals": totals,
        "averages": averages,
        "rates": {
            "seat_utilization": seat_utilization_rate,
            "activation_rate": activation_rate,
        },
        "percentiles": {
            "seat_utilization": {
                "p50": _percentile(seat_utilizations, 50),
                "p90": _percentile(seat_utilizations, 90),
            },
            "submission_count": {
                "p50": _percentile(submission_counts, 50),
                "p90": _percentile(submission_counts, 90),
            },
            "accepted_members": {
                "p50": _percentile(accepted_members, 50),
                "p90": _percentile(accepted_members, 90),
            },
        },
    }


async def _distinct_accepted_users(
    db: AsyncSession,
    *,
    tenant_ids: Sequence[str],
) -> int:
    if not tenant_ids:
        return 0
    value = await db.scalar(
        select(func.count(func.distinct(TenantMember.user_id)))
        .select_from(TenantMember)
        .join(User, User.id == TenantMember.user_id)
        .where(
            TenantMember.tenant_id.in_(list(tenant_ids)),
            User.is_test_account.is_(False),
        )
    )
    return int(value or 0)


async def _distinct_accepted_users_by_plan(
    db: AsyncSession,
) -> dict[str, int]:
    rows = await db.execute(
        select(
            Tenant.plan_id,
            func.count(func.distinct(TenantMember.user_id)),
        )
        .select_from(TenantMember)
        .join(Tenant, Tenant.id == TenantMember.tenant_id)
        .join(
            TenantBenchmarkOptIn,
            TenantBenchmarkOptIn.tenant_id == Tenant.id,
        )
        .join(User, User.id == TenantMember.user_id)
        .where(
            Tenant.active.is_(True),
            TenantBenchmarkOptIn.opted_in.is_(True),
            User.is_test_account.is_(False),
        )
        .group_by(Tenant.plan_id)
    )
    return {str(plan_id or "unknown"): int(count or 0) for plan_id, count in rows.all()}


async def build_admin_tenant_benchmark(
    db: AsyncSession,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return suppressed, opt-in-only aggregate benchmark metrics."""
    current = _as_utc(now) or datetime.now(timezone.utc)
    # Only active tenants with an explicit true opt-in row can enter the cohort.
    # Missing rows (unknown) and false rows are excluded. Database failures are
    # intentionally allowed to propagate (fail closed).
    tenant_rows = (
        await db.execute(
            select(Tenant)
            .join(TenantBenchmarkOptIn, TenantBenchmarkOptIn.tenant_id == Tenant.id)
            .where(
                Tenant.active.is_(True),
                TenantBenchmarkOptIn.opted_in.is_(True),
            )
            .order_by(Tenant.plan_id.asc(), Tenant.id.asc())
        )
    ).scalars().all()
    tenants = list(tenant_rows)
    tenant_ids = [str(tenant.id) for tenant in tenants]
    metrics_by_tenant = await load_tenant_metrics_batch(db, tenants, now=current)
    distinct_users = await _distinct_accepted_users(db, tenant_ids=tenant_ids)
    cohort_reason = _suppression_reason(len(tenants), distinct_users)

    grouped_tenants: dict[str, list[Tenant]] = defaultdict(list)
    for tenant in tenants:
        grouped_tenants[str(tenant.plan_id or "unknown")].append(tenant)

    if cohort_reason is not None:
        suppressed_groups = len(grouped_tenants)
        return {
            "generated_at": current.isoformat(),
            "read_only": True,
            "group_by": BENCHMARK_GROUP_DIMENSION,
            "minimum_cohort": {
                "tenants": MINIMUM_COHORT_TENANTS,
                "distinct_users": MINIMUM_COHORT_USERS,
            },
            "suppressed": True,
            "suppression": {
                "suppressed": True,
                "reason": cohort_reason,
                "minimum_tenants": MINIMUM_COHORT_TENANTS,
                "minimum_distinct_users": MINIMUM_COHORT_USERS,
                "suppressed_groups": suppressed_groups,
                "groups_suppressed": suppressed_groups,
                "complementary_suppressed_groups": 0,
                "note": (
                    "Aggregate benchmark metrics are withheld below five active "
                    "opted-in tenants or five distinct accepted member users; all "
                    "averages, percentiles and rates are suppressed."
                ),
            },
            "summary": None,
            "groups": [],
        }

    group_users = await _distinct_accepted_users_by_plan(db)
    group_records: list[dict[str, Any]] = []
    for plan_id, plan_tenants in sorted(grouped_tenants.items()):
        users = int(group_users.get(plan_id, 0))
        reason = _suppression_reason(len(plan_tenants), users)
        group_records.append(
            {
                "plan_id": plan_id,
                "tenants": plan_tenants,
                "distinct_users": users,
                "suppressed": reason is not None,
            }
        )

    hidden = [record for record in group_records if record["suppressed"]]
    publishable = [record for record in group_records if not record["suppressed"]]
    complementary_suppressed_groups = 0
    while hidden and publishable:
        hidden_tenant_ids = [
            str(tenant.id) for record in hidden for tenant in record["tenants"]
        ]
        hidden_tenants = sum(len(record["tenants"]) for record in hidden)
        hidden_users = (
            await _distinct_accepted_users(db, tenant_ids=hidden_tenant_ids)
            if hidden_tenant_ids
            else 0
        )
        if (
            hidden_tenants >= MINIMUM_COHORT_TENANTS
            and hidden_users >= MINIMUM_COHORT_USERS
        ):
            break
        # Complementary suppression: keep hiding the smallest publishable group
        # until the combined hidden set itself meets both floors (or nothing is
        # left to publish), so totals cannot be differenced to one small group.
        complementary = min(
            publishable,
            key=lambda record: (
                len(record["tenants"]),
                int(record["distinct_users"]),
                str(record["plan_id"]),
            ),
        )
        complementary["suppressed"] = True
        complementary["complementary"] = True
        hidden.append(complementary)
        publishable = [record for record in publishable if record is not complementary]
        complementary_suppressed_groups += 1

    suppressed_groups = len(group_records) - len(publishable)
    groups = [
        {
            "plan_id": record["plan_id"],
            **_aggregate_metrics(
                record["tenants"],
                metrics_by_tenant,
                distinct_user_count=record["distinct_users"],
            ),
        }
        for record in publishable
    ]
    groups.sort(key=lambda group: str(group["plan_id"]))
    summary = _aggregate_metrics(
        tenants,
        metrics_by_tenant,
        distinct_user_count=distinct_users,
    )
    return {
        "generated_at": current.isoformat(),
        "read_only": True,
        "group_by": BENCHMARK_GROUP_DIMENSION,
        "minimum_cohort": {
            "tenants": MINIMUM_COHORT_TENANTS,
            "distinct_users": MINIMUM_COHORT_USERS,
        },
        "suppressed": False,
        "suppression": {
            "suppressed": False,
            "reason": "groups_below_minimum" if suppressed_groups else None,
            "minimum_tenants": MINIMUM_COHORT_TENANTS,
            "minimum_distinct_users": MINIMUM_COHORT_USERS,
            "suppressed_groups": suppressed_groups,
            "groups_suppressed": suppressed_groups,
            "complementary_suppressed_groups": complementary_suppressed_groups,
            "note": (
                "Groups below five tenants or five distinct accepted member users "
                "are withheld with all metrics. Additional groups are hidden as "
                "needed so the combined hidden set also meets both floors."
                if suppressed_groups
                else "All published groups meet the five-tenant and five-user floor."
            ),
        },
        "summary": summary,
        "groups": groups,
    }
