"""Admin operations: needs-attention queue and aggregated dependency health.

The payloads here are operational metadata only. They never include customer
identifiers, document content, credentials, connection strings or raw provider
errors. Every probe is independently bounded so one failed dependency cannot
blank the rest of the response.
"""

from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logging import get_logger
from ..core.redis import redis_manager
from ..database import models
from . import worker_health_service

logger = get_logger(__name__)

ACTIVE_JOB_STATUSES = ("queued", "pending", "processing", "running")
PAST_DUE_STATUSES = ("past_due", "on_hold")
STUCK_AFTER = timedelta(minutes=15)
DOMAIN_EXPIRY_WINDOW = timedelta(days=30)
DOMAIN_CRITICAL_WINDOW = timedelta(days=7)
HEALTH_CACHE_SECONDS = 45

_health_cache: tuple[float, dict[str, Any]] | None = None
_health_refill_lock = asyncio.Lock()


def reset_admin_operations_cache() -> None:
    """Test/operator seam: discard the in-process health snapshot."""
    global _health_cache
    _health_cache = None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _age_seconds(value: datetime | None, now: datetime) -> int | None:
    if value is None:
        return None
    return max(0, int((now - value).total_seconds()))


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _days_until(value: datetime | None, now: datetime) -> int | None:
    normalized = _as_utc(value)
    if normalized is None:
        return None
    return math.ceil((normalized - now).total_seconds() / 86400)


def _expiry_severity(*values: datetime | None, now: datetime) -> str:
    """Past and near-term expiry is critical; anything inside 30 days is high."""
    normalized = [_as_utc(value) for value in values]
    if any(value is not None and value <= now + DOMAIN_CRITICAL_WINDOW for value in normalized):
        return "critical"
    return "high"


def _section(
    status: str,
    observed_at: str,
    detail: str | None = None,
    **metrics: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"status": status, "observed_at": observed_at}
    if detail:
        payload["detail"] = detail
    payload.update(metrics)
    return payload


def _worst(statuses: list[str]) -> str:
    if "unhealthy" in statuses:
        return "unhealthy"
    if "degraded" in statuses:
        return "degraded"
    return "healthy"


def _bounded_text(value: str | None, *, max_length: int = 240) -> str:
    cleaned = " ".join((value or "").split())
    return cleaned if len(cleaned) <= max_length else cleaned[: max_length - 1] + "…"


def _capacity_status(status: str) -> str:
    if status in {"critical", "exhausted", "misconfigured", "unavailable"}:
        return "unhealthy"
    if status in {"unconfigured", "warning", "unknown"}:
        return "degraded"
    return "healthy"


async def _safe_rollback(db: AsyncSession) -> None:
    try:
        await db.rollback()
    except Exception:
        pass


def _attention_item(
    *,
    key: str,
    title: str,
    severity: str,
    owner: str,
    count: int,
    oldest_at: datetime | None,
    href: str,
    detail: str,
    source_status: str = "ok",
    next_expiry_at: datetime | None = None,
    days_until_expiry: int | None = None,
    metadata_status: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "key": key,
        "title": title,
        "severity": severity,
        "owner": owner,
        "count": count,
        "oldest_at": _iso(oldest_at),
        "href": href,
        "detail": detail,
        "source_status": source_status,
    }
    if next_expiry_at is not None:
        payload["next_expiry_at"] = _iso(next_expiry_at)
    if days_until_expiry is not None:
        payload["days_until_expiry"] = days_until_expiry
    if metadata_status is not None:
        payload["metadata_status"] = metadata_status
    return payload


async def _count_and_oldest(db: AsyncSession, statement) -> tuple[int, datetime | None]:
    row = (await db.execute(statement)).one()
    return int(row[0] or 0), row[1]


async def get_attention(db: AsyncSession) -> dict[str, Any]:
    """Aggregate actionable billing and job failures for the Overview panel."""
    now = datetime.now(timezone.utc)
    items: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []

    # Failed provider webhooks stay visible until an operator acknowledges or
    # genuinely reconciles them. Acknowledgement never changes provider state.
    try:
        count, oldest = await _count_and_oldest(
            db,
            select(
                func.count(models.BillingWebhookEvent.id),
                func.min(models.BillingWebhookEvent.received_at),
            ).where(
                models.BillingWebhookEvent.status == "failed",
                models.BillingWebhookEvent.acknowledged_at.is_(None),
            ),
        )
        sources.append({"key": "billing.webhooks", "status": "ok", "count": count})
        if count:
            items.append(
                _attention_item(
                    key="billing.webhooks",
                    title="Unacknowledged billing webhook failures",
                    severity="critical",
                    owner="Billing",
                    count=count,
                    oldest_at=oldest,
                    href="/admin?tab=billing&webhook_status=failed&acknowledged=false&status=failed#admin-billing-webhooks",
                    detail="Review the provider event and reconcile or acknowledge it with a reason.",
                )
            )
    except Exception:
        await _safe_rollback(db)
        sources.append(
            {
                "key": "billing.webhooks",
                "status": "unavailable",
                "detail": "Webhook failures could not be checked",
            }
        )

    try:
        count, oldest = await _count_and_oldest(
            db,
            select(
                func.count(models.Subscription.id),
                func.min(models.Subscription.updated_at),
            ).where(models.Subscription.status.in_(PAST_DUE_STATUSES)),
        )
        sources.append({"key": "billing.subscriptions", "status": "ok", "count": count})
        if count:
            items.append(
                _attention_item(
                    key="billing.subscriptions",
                    title="Past-due or on-hold subscriptions",
                    severity="high",
                    owner="Billing",
                    count=count,
                    oldest_at=oldest,
                    href="/admin?tab=billing&subscription_status=past_due&status=past_due#admin-billing",
                    detail="Check provider retry state and whether the account needs support.",
                )
            )
    except Exception:
        await _safe_rollback(db)
        sources.append(
            {
                "key": "billing.subscriptions",
                "status": "unavailable",
                "detail": "Past-due subscriptions could not be checked",
            }
        )

    try:
        count, oldest = await _count_and_oldest(
            db,
            select(
                func.count(models.Payment.id),
                func.min(models.Payment.created_at),
            ).where(models.Payment.status == "failed"),
        )
        sources.append({"key": "billing.payments", "status": "ok", "count": count})
        if count:
            items.append(
                _attention_item(
                    key="billing.payments",
                    title="Failed payments",
                    severity="critical",
                    owner="Billing",
                    count=count,
                    oldest_at=oldest,
                    href="/admin?tab=billing&payment_status=failed&status=failed#admin-billing",
                    detail="Failed payments stay visible until the provider outcome is reconciled.",
                )
            )
    except Exception:
        await _safe_rollback(db)
        sources.append(
            {
                "key": "billing.payments",
                "status": "unavailable",
                "detail": "Failed payments could not be checked",
            }
        )

    # Redis is the admission layer; the durable finalization row is the
    # cross-store arbiter. Count both, but never mutate either from this view.
    cutoff = now - STUCK_AFTER
    stuck_parts: list[tuple[int, datetime | None]] = []
    partial_jobs = False
    try:
        stuck_parts.append(
            await _count_and_oldest(
                db,
                select(
                    func.count(models.Compilation.id),
                    func.min(models.Compilation.created_at),
                ).where(
                    models.Compilation.status.in_(ACTIVE_JOB_STATUSES),
                    models.Compilation.created_at < cutoff,
                ),
            )
        )
    except Exception:
        await _safe_rollback(db)
        partial_jobs = True
    try:
        stuck_parts.append(
            await _count_and_oldest(
                db,
                select(
                    func.count(models.JobFinalization.id),
                    func.min(models.JobFinalization.created_at),
                ).where(
                    models.JobFinalization.state.in_(("pending", "committing")),
                    models.JobFinalization.created_at < cutoff,
                ),
            )
        )
    except Exception:
        await _safe_rollback(db)
        partial_jobs = True

    stuck_count = sum(part[0] for part in stuck_parts)
    stuck_oldest_values = [part[1] for part in stuck_parts if part[1] is not None]
    stuck_oldest = min(stuck_oldest_values) if stuck_oldest_values else None
    jobs_status = "unavailable" if partial_jobs and not stuck_parts else ("partial" if partial_jobs else "ok")
    sources.append({"key": "jobs.stuck", "status": jobs_status, "count": stuck_count})
    if stuck_count:
        items.append(
            _attention_item(
                key="jobs.stuck",
                title="Jobs stuck beyond 15 minutes",
                severity="high",
                owner="Platform",
                count=stuck_count,
                oldest_at=stuck_oldest,
                href="/admin?tab=analytics&job_status=processing&queue=stuck#admin-job-queue",
                detail="Inspect the queue before retrying or cancelling; no action runs automatically.",
                source_status=jobs_status,
            )
        )

    # Custom-domain metadata is externally owned. Known expiry values are
    # actionable; null values stay explicitly unknown instead of being treated
    # as far-future or healthy. Only timestamps and counts cross this boundary.
    try:
        domain_rows = (
            await db.execute(
                select(
                    models.Tenant.domain_verified_at,
                    models.Tenant.domain_expires_at,
                    models.Tenant.domain_certificate_expires_at,
                    models.Tenant.created_at,
                ).where(models.Tenant.custom_domain.is_not(None))
            )
        ).all()
        domain_total = len(domain_rows)
        unverified_rows = [row for row in domain_rows if row[0] is None]
        domain_expiring_rows = [
            row
            for row in domain_rows
            if _as_utc(row[1]) is not None and _as_utc(row[1]) <= now + DOMAIN_EXPIRY_WINDOW
        ]
        certificate_expiring_rows = [
            row
            for row in domain_rows
            if _as_utc(row[2]) is not None and _as_utc(row[2]) <= now + DOMAIN_EXPIRY_WINDOW
        ]
        unknown_domain_expiry = sum(1 for row in domain_rows if _as_utc(row[1]) is None)
        unknown_certificate_expiry = sum(1 for row in domain_rows if _as_utc(row[2]) is None)

        if not domain_total:
            metadata_status = "complete"
            source_status = "ok"
            source_detail = "No custom domains are configured."
        elif unknown_domain_expiry == domain_total and unknown_certificate_expiry == domain_total:
            metadata_status = "unknown"
            source_status = "partial"
            source_detail = (
                "Certificate/DNS expiry metadata is not configured; "
                "expiry is unknown for every custom domain."
            )
            if unverified_rows:
                source_detail += f" {len(unverified_rows)} of {domain_total} custom domains are unverified."
        elif unknown_domain_expiry or unknown_certificate_expiry or unverified_rows:
            metadata_status = "partial"
            source_status = "partial"
            parts: list[str] = []
            unknown = max(unknown_domain_expiry, unknown_certificate_expiry)
            if unknown:
                parts.append(f"{unknown} of {domain_total} custom domains have unknown expiry metadata")
            if unverified_rows:
                parts.append(f"{len(unverified_rows)} of {domain_total} custom domains are unverified")
            source_detail = "; ".join(parts) + "."
        else:
            metadata_status = "complete"
            source_status = "ok"
            source_detail = "All custom-domain expiry metadata is known."

        sources.append(
            {
                "key": "domains.custom",
                "status": source_status,
                "count": domain_total,
                "metadata_status": metadata_status,
                "domain_expiring": len(domain_expiring_rows),
                "certificate_expiring": len(certificate_expiring_rows),
                "unverified": len(unverified_rows),
                "unknown_domain_expiry": unknown_domain_expiry,
                "unknown_certificate_expiry": unknown_certificate_expiry,
                "detail": source_detail,
            }
        )

        if domain_expiring_rows:
            next_domain_expiry = min(
                _as_utc(row[1]) for row in domain_expiring_rows if _as_utc(row[1]) is not None
            )
            oldest_domain = min(
                (_as_utc(row[3]) for row in domain_expiring_rows if row[3] is not None),
                default=None,
            )
            items.append(
                _attention_item(
                    key="domains.expiry",
                    title="Custom domains expiring within 30 days",
                    severity=_expiry_severity(
                        *(row[1] for row in domain_expiring_rows), now=now
                    ),
                    owner="Growth",
                    count=len(domain_expiring_rows),
                    oldest_at=oldest_domain,
                    href="/admin?tab=customers&domain_status=expiring&domain_window=30#admin-panel-customers",
                    detail="Renew or remove the custom domain before DNS resolution fails; no automatic action runs.",
                    source_status=source_status,
                    next_expiry_at=next_domain_expiry,
                    days_until_expiry=_days_until(next_domain_expiry, now),
                    metadata_status=metadata_status,
                )
            )

        if certificate_expiring_rows:
            next_certificate_expiry = min(
                _as_utc(row[2]) for row in certificate_expiring_rows if _as_utc(row[2]) is not None
            )
            oldest_certificate = min(
                (_as_utc(row[3]) for row in certificate_expiring_rows if row[3] is not None),
                default=None,
            )
            items.append(
                _attention_item(
                    key="domains.certificate_expiry",
                    title="Custom-domain certificates expiring within 30 days",
                    severity=_expiry_severity(
                        *(row[2] for row in certificate_expiring_rows), now=now
                    ),
                    owner="Growth",
                    count=len(certificate_expiring_rows),
                    oldest_at=oldest_certificate,
                    href="/admin?tab=customers&domain_certificate=expiring&domain_window=30#admin-panel-customers",
                    detail="Certificate renewal is externally managed; verify the host is still served after renewal.",
                    source_status=source_status,
                    next_expiry_at=next_certificate_expiry,
                    days_until_expiry=_days_until(next_certificate_expiry, now),
                    metadata_status=metadata_status,
                )
            )

        if unverified_rows:
            oldest_unverified = min(
                (_as_utc(row[3]) for row in unverified_rows if row[3] is not None),
                default=None,
            )
            items.append(
                _attention_item(
                    key="domains.verification",
                    title="Unverified custom domains",
                    severity="low",
                    owner="Growth",
                    count=len(unverified_rows),
                    oldest_at=oldest_unverified,
                    href="/admin?tab=customers&domain_status=unverified#admin-panel-customers",
                    detail="Ownership verification is incomplete; expiry remains unknown until DNS metadata is connected.",
                    source_status=source_status,
                    metadata_status=metadata_status,
                )
            )
    except Exception:
        await _safe_rollback(db)
        sources.append(
            {
                "key": "domains.custom",
                "status": "unavailable",
                "metadata_status": "unknown",
                "detail": "Custom-domain state could not be checked",
            }
        )

    # The incident timeline is the source of truth for operator-declared
    # outages. Active incidents surface individually so an on-call admin can
    # jump straight to the entry, while the source summary keeps the count
    # visible even when no other attention item fires.
    try:
        active_incidents = (
            await db.execute(
                select(models.AdminIncident)
                .where(
                    models.AdminIncident.status == "open",
                    models.AdminIncident.ended_at.is_(None),
                )
                .order_by(models.AdminIncident.started_at.asc())
            )
        ).scalars().all()
        sources.append({"key": "incidents.active", "status": "ok", "count": len(active_incidents)})
        for incident in active_incidents:
            items.append(
                _attention_item(
                    key=f"incidents.{incident.id}",
                    title=incident.title,
                    severity=incident.severity,
                    owner=incident.owner,
                    count=1,
                    oldest_at=incident.started_at,
                    href=f"/admin?tab=operations&incident={incident.id}#admin-incident-timeline",
                    detail=_bounded_text(incident.summary) or "Active incident without a summary.",
                )
            )
    except Exception:
        await _safe_rollback(db)
        sources.append(
            {
                "key": "incidents.active",
                "status": "unavailable",
                "detail": "Active incidents could not be checked",
            }
        )

    items.sort(key=lambda item: (item["severity"] != "critical", item["severity"] != "high", item["title"]))
    unavailable = any(source["status"] == "unavailable" for source in sources)
    partial = any(source["status"] in {"partial", "unavailable"} for source in sources)
    return {
        "generated_at": now.isoformat(),
        "overall": "attention" if items or unavailable else "clear",
        "partial": partial,
        "items": items,
        "sources": sources,
    }


async def _probe_database(db: AsyncSession) -> tuple[str, str | None]:
    try:
        await asyncio.wait_for(db.execute(text("SELECT 1")), timeout=5)
        return "healthy", None
    except Exception:
        await _safe_rollback(db)
        return "unhealthy", "Database probe failed"


async def _probe_redis() -> tuple[str, str | None]:
    try:
        client = redis_manager.redis_client
        if client is None:
            return "unhealthy", "Redis is not configured"
        await asyncio.wait_for(client.ping(), timeout=5)
        return "healthy", None
    except Exception:
        return "unhealthy", "Redis probe failed"


async def _probe_redis_cache() -> tuple[str, str | None]:
    try:
        client = redis_manager.redis_cache_client
        if client is None:
            return "unhealthy", "Cache Redis is not configured"
        await asyncio.wait_for(client.ping(), timeout=5)
        return "healthy", None
    except Exception:
        return "unhealthy", "Cache Redis probe failed"


async def _probe_storage() -> tuple[str, str | None]:
    try:
        from . import storage_service

        ok, _detail = await asyncio.wait_for(
            asyncio.to_thread(storage_service.probe), timeout=8
        )
        return ("healthy", None) if ok else ("unhealthy", "Object storage probe failed")
    except Exception:
        return "unhealthy", "Object storage probe failed"


async def _probe_capacity() -> tuple[str, str | None, dict[str, Any]]:
    try:
        from .redis_capacity_service import redis_capacity_service

        snapshot = await asyncio.wait_for(redis_capacity_service.snapshot(), timeout=6)
        status = _capacity_status(snapshot.status)
        metrics = {
            "provider": snapshot.provider,
            "configured": snapshot.configured,
            "utilization_ratio": snapshot.utilization_ratio,
        }
        detail = "Capacity probe is unconfigured" if snapshot.status == "unconfigured" else None
        return status, detail, metrics
    except Exception:
        return "unhealthy", "Redis capacity probe failed", {}


def _compilation_status_columns(since: datetime) -> list[Any]:
    created_in_window = models.Compilation.created_at >= since
    columns: list[Any] = [
        func.count().filter(created_in_window).label("total_24h"),
    ]
    for label, status in (
        ("queued_24h", "queued"),
        ("pending_24h", "pending"),
        ("processing_24h", "processing"),
        ("running_24h", "running"),
        ("completed_24h", "completed"),
        ("failed_24h", "failed"),
    ):
        columns.append(
            func.count()
            .filter(created_in_window, models.Compilation.status == status)
            .label(label)
        )
    return columns


def _stuck_columns(now: datetime) -> list[Any]:
    cutoff = now - STUCK_AFTER
    active = models.Compilation.status.in_(ACTIVE_JOB_STATUSES)
    return [
        func.count()
        .filter(active, models.Compilation.created_at < cutoff)
        .label("stuck_compilations"),
        select(func.count(models.JobFinalization.id))
        .where(
            models.JobFinalization.state.in_(("pending", "committing")),
            models.JobFinalization.created_at < cutoff,
        )
        .scalar_subquery()
        .label("stale_finalizations"),
        func.min(models.Compilation.created_at)
        .filter(active)
        .label("oldest_active_at"),
    ]


def _duration_columns(now: datetime) -> list[Any]:
    since = now - timedelta(hours=24)
    recent_completed = (
        select(models.Compilation.compilation_time)
        .where(
            models.Compilation.created_at >= since,
            models.Compilation.status == "completed",
            models.Compilation.compilation_time.is_not(None),
        )
        .order_by(models.Compilation.created_at.desc())
        .limit(500)
        .subquery()
    )
    return [
        select(func.array_agg(recent_completed.c.compilation_time))
        .scalar_subquery()
        .label("durations")
    ]


def _snapshot_from_row(row: Any) -> dict[str, Any]:
    data = row._mapping
    return {
        "total_24h": int(data.get("total_24h") or 0),
        "queued_24h": int(data.get("queued_24h") or 0),
        "pending_24h": int(data.get("pending_24h") or 0),
        "processing_24h": int(data.get("processing_24h") or 0),
        "running_24h": int(data.get("running_24h") or 0),
        "completed_24h": int(data.get("completed_24h") or 0),
        "failed_24h": int(data.get("failed_24h") or 0),
        "stuck_compilations": int(data.get("stuck_compilations") or 0),
        "stale_finalizations": int(data.get("stale_finalizations") or 0),
        "oldest_active_at": data.get("oldest_active_at"),
        "durations": list(data.get("durations") or []),
    }


async def _load_snapshot(db: AsyncSession, columns: list[Any]) -> dict[str, Any]:
    row = (await db.execute(select(*columns))).one()
    return _snapshot_from_row(row)


async def _compilation_job_snapshot(db: AsyncSession, now: datetime) -> dict[str, Any]:
    since = now - timedelta(hours=24)
    return await _load_snapshot(
        db,
        [
            *_compilation_status_columns(since),
            *_stuck_columns(now),
            *_duration_columns(now),
        ],
    )


async def _billing_metrics(db: AsyncSession, now: datetime) -> dict[str, Any]:
    failed_webhooks = (
        select(func.count(models.BillingWebhookEvent.id))
        .where(
            models.BillingWebhookEvent.status == "failed",
            models.BillingWebhookEvent.acknowledged_at.is_(None),
        )
        .scalar_subquery()
    )
    failed_payments = (
        select(func.count(models.Payment.id))
        .where(models.Payment.status == "failed")
        .scalar_subquery()
    )
    past_due = (
        select(func.count(models.Subscription.id))
        .where(models.Subscription.status.in_(PAST_DUE_STATUSES))
        .scalar_subquery()
    )
    row = (await db.execute(select(failed_webhooks, failed_payments, past_due))).one()
    return {
        "failed_webhooks": int(row[0] or 0),
        "failed_payments": int(row[1] or 0),
        "past_due_subscriptions": int(row[2] or 0),
        "observed_at": now.isoformat(),
    }


async def _job_metrics(
    db: AsyncSession,
    now: datetime,
    *,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if snapshot is None:
        since = now - timedelta(hours=24)
        snapshot = await _load_snapshot(
            db,
            [*_compilation_status_columns(since), *_stuck_columns(now)],
        )
    return {
        "queued": snapshot["queued_24h"] + snapshot["pending_24h"],
        "processing": snapshot["processing_24h"] + snapshot["running_24h"],
        "stuck": snapshot["stuck_compilations"] + snapshot["stale_finalizations"],
        "oldest_active_age_seconds": _age_seconds(snapshot["oldest_active_at"], now),
    }


async def _compilation_metrics(
    db: AsyncSession,
    now: datetime,
    *,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if snapshot is None:
        since = now - timedelta(hours=24)
        snapshot = await _load_snapshot(
            db,
            [*_compilation_status_columns(since), *_duration_columns(now)],
        )
    completed = snapshot["completed_24h"]
    failed = snapshot["failed_24h"]
    total = snapshot["total_24h"]
    values = sorted(
        float(value)
        for value in snapshot["durations"]
        if value is not None and float(value) >= 0
    )
    p95 = values[min(len(values) - 1, int(len(values) * 0.95))] if values else None
    return {
        "completed_24h": completed,
        "failed_24h": failed,
        "failure_rate": round((failed / total) * 100, 1) if total else 0.0,
        "p95_seconds": round(p95, 2) if p95 is not None else None,
        "sample_size": total,
    }


async def _collect_worker_health(now: datetime) -> dict[str, Any]:
    try:
        return await worker_health_service.get_worker_health(now=now)
    except Exception:
        # The worker reader already returns a fixed outage payload; keep this
        # boundary so an unexpected bug cannot blank the rest of the aggregate.
        return worker_health_service.unavailable_worker_health(now=now)


async def _compute_health(db: AsyncSession, now_mono: float) -> dict[str, Any]:
    global _health_cache
    now = datetime.now(timezone.utc)
    observed = now.isoformat()
    sections: dict[str, dict[str, Any]] = {}

    probes = (
        ("database", lambda: _probe_database(db)),
        ("redis", _probe_redis),
        ("redis_cache", _probe_redis_cache),
        ("storage", _probe_storage),
        ("capacity", _probe_capacity),
    )
    results = await asyncio.gather(
        *(probe() for _key, probe in probes), return_exceptions=True
    )
    for (key, _probe), result in zip(probes, results):
        if key == "capacity":
            if isinstance(result, BaseException):
                capacity_status, capacity_detail, capacity_metrics = (
                    "unhealthy",
                    "Redis capacity probe failed",
                    {},
                )
            else:
                capacity_status, capacity_detail, capacity_metrics = result
            sections["capacity"] = _section(
                capacity_status, observed, capacity_detail, **capacity_metrics
            )
            continue
        if isinstance(result, BaseException):
            status, detail = "unhealthy", f"{key} probe failed"
        else:
            status, detail = result
        sections[key] = _section(status, observed, detail)

    workers_task = asyncio.create_task(_collect_worker_health(now))
    try:
        try:
            billing = await _billing_metrics(db, now)
            billing_observed = billing.pop("observed_at")
            billing_status = (
                "degraded"
                if any(
                    billing[key]
                    for key in ("failed_webhooks", "failed_payments", "past_due_subscriptions")
                )
                else "healthy"
            )
            sections["billing"] = _section(billing_status, billing_observed, **billing)
        except Exception:
            await _safe_rollback(db)
            sections["billing"] = _section(
                "unhealthy", observed, "Billing counters could not be checked"
            )

        snapshot: dict[str, Any] | None = None
        try:
            snapshot = await _compilation_job_snapshot(db, now)
        except Exception:
            await _safe_rollback(db)

        try:
            jobs = await _job_metrics(db, now, snapshot=snapshot)
            stuck = jobs["stuck"]
            jobs_status = "unhealthy" if stuck >= 5 else ("degraded" if stuck else "healthy")
            sections["job_queue"] = _section(jobs_status, observed, **jobs)
        except Exception:
            await _safe_rollback(db)
            sections["job_queue"] = _section(
                "unhealthy", observed, "Job queue metrics could not be checked"
            )

        try:
            compilations = await _compilation_metrics(db, now, snapshot=snapshot)
            failure_rate = compilations["failure_rate"]
            p95 = compilations["p95_seconds"]
            if failure_rate >= 50 or (p95 is not None and p95 >= 60):
                compile_status = "unhealthy"
            elif failure_rate >= 25 or (p95 is not None and p95 >= 30):
                compile_status = "degraded"
            else:
                compile_status = "healthy"
            sections["compilations"] = _section(compile_status, observed, **compilations)
        except Exception:
            await _safe_rollback(db)
            sections["compilations"] = _section(
                "unhealthy", observed, "Compile metrics could not be checked"
            )
    finally:
        workers = await workers_task
    sections["workers"] = worker_health_service.worker_health_section(workers)

    payload = {
        "generated_at": observed,
        "status": _worst([section["status"] for section in sections.values()]),
        "sections": sections,
        "workers": workers,
    }
    _health_cache = (now_mono + HEALTH_CACHE_SECONDS, payload)
    return payload


async def get_health(db: AsyncSession, *, use_cache: bool = True) -> dict[str, Any]:
    """Compose dependency, queue, billing and compile health for admins."""
    global _health_cache
    now_mono = time.monotonic()
    if use_cache and _health_cache is not None and now_mono < _health_cache[0]:
        return _health_cache[1]
    if not use_cache:
        return await _compute_health(db, now_mono)
    async with _health_refill_lock:
        now_mono = time.monotonic()
        if _health_cache is not None and now_mono < _health_cache[0]:
            return _health_cache[1]
        return await _compute_health(db, now_mono)
