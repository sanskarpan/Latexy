"""Durable admin alerts with evaluation, acknowledgement and snoozing."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logging import get_logger
from ..database import models
from .admin_audit_service import AdminActor, record_admin_audit

logger = get_logger(__name__)

ACTIVE_STATES = ("open", "acknowledged", "snoozed")
RUNBOOK_URL = "https://github.com/sanskarpan/Latexy/blob/main/docs/ADMIN_CONTROL_ROOM.md"
FAILURE_GRACE = timedelta(minutes=5)


def _alert_row(row: models.AdminAlert) -> dict[str, Any]:
    return {
        "id": row.id,
        "kind": row.kind,
        "severity": row.severity,
        "owner": row.owner,
        "title": row.title,
        "dedupe_key": row.dedupe_key,
        "payload": row.payload or {},
        "runbook_url": row.runbook_url,
        "state": row.state,
        "occurrence_count": row.occurrence_count,
        "first_seen_at": row.first_seen_at.isoformat() if row.first_seen_at else None,
        "last_seen_at": row.last_seen_at.isoformat() if row.last_seen_at else None,
        "acknowledged_by": row.acknowledged_by,
        "acknowledged_at": row.acknowledged_at.isoformat() if row.acknowledged_at else None,
        "acknowledgement_note": row.acknowledgement_note,
        "snoozed_by": row.snoozed_by,
        "snoozed_at": row.snoozed_at.isoformat() if row.snoozed_at else None,
        "snooze_until": row.snooze_until.isoformat() if row.snooze_until else None,
        "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
        "resolution": row.resolution,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _signal(
    *,
    kind: str,
    severity: str,
    owner: str,
    title: str,
    dedupe_key: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    return {
        "kind": kind,
        "severity": severity,
        "owner": owner,
        "title": title,
        "dedupe_key": dedupe_key,
        "payload": payload,
        "runbook_url": RUNBOOK_URL,
    }


async def _failure_signal(
    db: AsyncSession,
    *,
    model,
    status_condition,
    kind: str,
    severity: str,
    owner: str,
    title: str,
    dedupe_key: str,
    timestamp_column,
    now: datetime,
) -> dict[str, Any] | None:
    count, oldest, newest = (
        await db.execute(
            select(func.count(model.id), func.min(timestamp_column), func.max(timestamp_column)).where(status_condition)
        )
    ).one()
    count = int(count or 0)
    if count == 0 or oldest is None:
        return None
    age = int((now - oldest).total_seconds())
    if age < int(FAILURE_GRACE.total_seconds()):
        return None
    return _signal(
        kind=kind,
        severity=severity,
        owner=owner,
        title=title,
        dedupe_key=dedupe_key,
        payload={
            "count": count,
            "oldest_age_seconds": age,
            "first_event_at": oldest.isoformat(),
            "last_event_at": (newest or oldest).isoformat(),
            "stale": age > 7 * 86400,
        },
    )


async def collect_signals(db: AsyncSession, now: datetime) -> list[dict[str, Any]]:
    """Return current alertable conditions; no PII or provider errors.

    Each rule runs inside its own savepoint. A rule that raises — including a
    database error — is rolled back to that savepoint and logged by rule name,
    so it cannot suppress the remaining rules in the shared transaction.
    """
    signals: list[dict[str, Any]] = []

    async def webhook_failures() -> dict[str, Any] | None:
        return await _failure_signal(
            db,
            model=models.BillingWebhookEvent,
            status_condition=(
                (models.BillingWebhookEvent.status == "failed")
                & models.BillingWebhookEvent.acknowledged_at.is_(None)
            ),
            kind="billing.webhook_failures",
            severity="critical",
            owner="Billing",
            title="Unacknowledged billing webhook failures",
            dedupe_key="billing.webhook_failures",
            timestamp_column=models.BillingWebhookEvent.received_at,
            now=now,
        )

    async def failed_payments() -> dict[str, Any] | None:
        return await _failure_signal(
            db,
            model=models.Payment,
            status_condition=(models.Payment.status == "failed"),
            kind="billing.failed_payments",
            severity="critical",
            owner="Billing",
            title="Failed payments need reconciliation",
            dedupe_key="billing.failed_payments",
            timestamp_column=models.Payment.created_at,
            now=now,
        )

    async def past_due() -> dict[str, Any] | None:
        count = int(
            (
                await db.execute(
                    select(func.count(models.Subscription.id)).where(
                        models.Subscription.status.in_(("past_due", "on_hold"))
                    )
                )
            ).scalar()
            or 0
        )
        if not count:
            return None
        return _signal(
            kind="billing.past_due",
            severity="high",
            owner="Billing",
            title="Past-due or on-hold subscriptions",
            dedupe_key="billing.past_due",
            payload={"count": count},
        )

    async def dunning_recovery() -> dict[str, Any] | None:
        """Advisory when dunning volume is large enough to need an owner.

        The durable alert is aggregate-only and never changes a subscription.
        The existing ``billing.past_due`` rule remains the per-case canary; this
        advisory highlights a recovery backlog that deserves review.
        """

        count, oldest = (
            await db.execute(
                select(
                    func.count(models.Subscription.id),
                    func.min(models.Subscription.updated_at),
                ).where(models.Subscription.status.in_(("past_due", "on_hold")))
            )
        ).one()
        count = int(count or 0)
        if count < 5:
            return None
        age = int((now - oldest).total_seconds()) if oldest is not None else None
        return _signal(
            kind="billing.dunning_recovery",
            severity="medium",
            owner="Billing",
            title="Dunning recovery backlog needs review",
            dedupe_key="billing.dunning_recovery",
            payload={
                "count": count,
                "oldest_age_seconds": age,
                "advisory": True,
                "automatic_downgrade": False,
                "automatic_refund": False,
            },
        )
    async def plan_health() -> list[dict[str, Any]]:
        # Advisory plan-risk flags (weekly/lifetime refund, churn and chargeback
        # outliers). The signal payload is aggregate-only and explicitly says a
        # human must review it; no billing mutation is triggered here.
        from .admin_plan_health_service import collect_alert_signals

        return await collect_alert_signals(db, now)

    async def stuck_jobs() -> dict[str, Any] | None:
        cutoff = now - timedelta(minutes=15)
        stuck_compilations = int(
            (
                await db.execute(
                    select(func.count(models.Compilation.id)).where(
                        models.Compilation.status.in_(("queued", "pending", "processing", "running")),
                        models.Compilation.created_at < cutoff,
                    )
                )
            ).scalar()
            or 0
        )
        stale_finalizations = int(
            (
                await db.execute(
                    select(func.count(models.JobFinalization.id)).where(
                        models.JobFinalization.state.in_(("pending", "committing")),
                        models.JobFinalization.created_at < cutoff,
                    )
                )
            ).scalar()
            or 0
        )
        stuck = stuck_compilations + stale_finalizations
        if not stuck:
            return None
        return _signal(
            kind="jobs.stuck",
            severity="high",
            owner="Platform",
            title="Jobs stuck beyond 15 minutes",
            dedupe_key="jobs.stuck",
            payload={"count": stuck},
        )

    async def spend_signals() -> list[dict[str, Any]]:
        # Spend signals are aggregate-only. Per-user cap and anomaly details stay
        # in the Growth tab; the alert strip never receives account identifiers.
        from .admin_ai_cost_service import collect_spend_signals

        return await collect_spend_signals(db, now)

    async def unverified_domains() -> dict[str, Any] | None:
        count = int(
            (
                await db.execute(
                    select(func.count(models.Tenant.id)).where(
                        models.Tenant.custom_domain.is_not(None),
                        models.Tenant.domain_verified_at.is_(None),
                    )
                )
            ).scalar()
            or 0
        )
        if not count:
            return None
        return _signal(
            kind="domains.unverified",
            severity="low",
            owner="Growth",
            title="Unverified custom domains",
            dedupe_key="domains.unverified",
            payload={
                "count": count,
                "expiry_metadata_configured": False,
            },
        )

    async def dead_letters() -> dict[str, Any] | None:
        """Alert when tasks have exhausted retries and no operator has resolved them."""
        from ..core.redis import get_sync_redis_client
        from . import dlq_service

        try:
            summary = await asyncio.wait_for(
                asyncio.to_thread(
                    dlq_service.list_entries,
                    get_sync_redis_client(),
                    limit=1,
                ),
                timeout=2.0,
            )
        except Exception:  # noqa: BLE001 - the rule loop isolates/logs failures
            return None
        total = int(summary.get("total_entries") or 0)
        if total <= 0:
            return None
        return _signal(
            kind="queue.dead_letters",
            severity="high",
            owner="Platform",
            title="Dead-letter queue has failed tasks",
            dedupe_key="queue.dead_letters",
            payload={
                "count": total,
                "tasks": int(summary.get("total_tasks") or 0),
                "retryable_entries": sum(
                    int(task.get("retryable_entries") or 0)
                    for task in summary.get("tasks") or []
                ),
            },
        )

    async def queue_backlog() -> list[dict[str, Any]]:
        # Aggregate-only: latest sampled depth/age per queue. No payloads and
        # no broker/Redis credentials cross this boundary.
        from .queue_snapshot_service import latest_snapshot_map, queue_status

        latest = await latest_snapshot_map(db)
        signals: list[dict[str, Any]] = []
        for queue, row in latest.items():
            status = queue_status(row.depth, row.oldest_age_seconds)
            if status == "healthy":
                continue
            signals.append(
                _signal(
                    kind="queue.backlog",
                    severity="high",
                    owner="Platform",
                    title=f"Queue {queue} is {status}",
                    dedupe_key=f"queue.backlog.{queue}",
                    payload={
                        "queue": queue,
                        "depth": row.depth,
                        "oldest_age_seconds": row.oldest_age_seconds,
                        "status": status,
                    },
                )
            )
        return signals

    async def email_delivery() -> list[dict[str, Any]]:
        # Reputation guardrails for the transactional stream. The service
        # computes aggregate-only rates from signed provider events; no
        # recipient addresses, subjects or payloads enter an alert.
        from .email_health_service import email_alert_signals

        return await email_alert_signals(db, now)

    async def redis_capacity() -> dict[str, Any] | None:
        # The public health snapshot is already cached (5 minutes) and returns
        # aggregate provider data only. Surface warning/critical/blind states in
        # the durable admin alert strip, which is the operator's on-call surface.
        from .redis_capacity_service import redis_capacity_service

        snapshot = await redis_capacity_service.snapshot()
        if snapshot.status in {"ok", "not_applicable"}:
            return None
        # AdminAlert severity is constrained to critical/high/medium/low by both
        # the database check constraint and the admin API contract. Map the
        # non-critical capacity warning state to "high" (the UI's warn tone)
        # instead of emitting an unpersistable "warning" value.
        severity = (
            "critical"
            if snapshot.status in {"critical", "exhausted", "unavailable", "misconfigured"}
            else "high"
        )
        return _signal(
            kind="capacity.redis",
            severity=severity,
            owner="Platform",
            title=f"Redis provider capacity is {snapshot.status}",
            dedupe_key="capacity.redis",
            payload={
                "status": snapshot.status,
                "provider": snapshot.provider,
                "configured": snapshot.configured,
                "monthly_requests": snapshot.monthly_requests,
                "request_limit": snapshot.request_limit,
                "utilization_ratio": snapshot.utilization_ratio,
            },
        )

    async def ai_fallback_rate() -> dict[str, Any] | None:
        # Aggregate-only routing signal evaluated on the existing five-minute
        # schedule. It never disables providers or includes per-user rows,
        # prompts or raw provider error text.
        from .admin_ai_fallbacks_service import ai_fallback_alert_signal

        return await ai_fallback_alert_signal(db, now)

    async def credential_health() -> list[dict[str, Any]]:
        # Read-only credential presence/validation/rotation health. Signals are
        # gated to deployment-required credentials and carry only static
        # provider ids and bounded counts.
        from .credential_health_service import credential_alert_signals

        return [_signal(**signal) for signal in await credential_alert_signals(db, now=now)]

    async def analytics_rollup_freshness() -> dict[str, Any] | None:
        # The daily rollup is read-only optimisation, but a missing/stale
        # snapshot silently forces every dashboard back to base tables. This
        # signal makes that operational failure page-visible. Payload is
        # aggregate-only: no user ids, content or query text.
        from .admin_daily_metrics_service import daily_metrics_freshness

        freshness = await daily_metrics_freshness(db, now=now)
        if freshness["fresh"]:
            return None
        reason = str(freshness.get("reason") or "unknown")
        return _signal(
            kind="analytics.rollup_stale",
            severity="high" if reason != "stale" else "medium",
            owner="Analytics",
            title=(
                "Daily analytics rollup has never been populated"
                if reason == "no_rollup"
                else "Daily analytics rollup is stale"
            ),
            dedupe_key="analytics.rollup_stale",
            payload={
                "reason": reason,
                "last_refreshed_at": freshness.get("last_refreshed_at"),
                "age_seconds": freshness.get("age_seconds"),
                "stale_after_seconds": freshness.get("stale_after_seconds"),
                "rollup_rows": freshness.get("rollup_rows", 0),
                "coverage_start": freshness.get("coverage_start"),
                "coverage_end": freshness.get("coverage_end"),
            },
        )

    async def synthetic_checks() -> list[dict[str, Any]]:
        # Required production smoke checks missing, never run, failed or stale.
        # Payloads are aggregate-safe: no failure summary, endpoint URL, run key
        # or credential ever enters an alert. Evaluated on the existing
        # five-minute maintenance schedule; no new Modal schedule is added.
        from .synthetic_check_service import collect_synthetic_alert_signals

        return await collect_synthetic_alert_signals(db, now)

    async def posthog_cdp_propagation() -> dict[str, Any] | None:
        # Privacy propagation must not silently fail or stall. Aggregate-only:
        # no subject digest, subject id, endpoint or destination credential.
        cutoff = now - timedelta(minutes=15)
        failed_count, failed_oldest, failed_newest = (
            await db.execute(
                select(
                    func.count(models.PosthogPropagationJob.id),
                    func.min(models.PosthogPropagationJob.created_at),
                    func.max(models.PosthogPropagationJob.updated_at),
                ).where(models.PosthogPropagationJob.status == "failed")
            )
        ).one()
        stale_count, stale_oldest, stale_newest = (
            await db.execute(
                select(
                    func.count(models.PosthogPropagationJob.id),
                    func.min(models.PosthogPropagationJob.created_at),
                    func.max(models.PosthogPropagationJob.updated_at),
                ).where(
                    models.PosthogPropagationJob.status.in_(("pending", "processing")),
                    models.PosthogPropagationJob.created_at < cutoff,
                )
            )
        ).one()
        failed_count = int(failed_count or 0)
        stale_count = int(stale_count or 0)
        if failed_count == 0 and stale_count == 0:
            return None
        timestamps = [
            value
            for value in (failed_oldest, stale_oldest)
            if value is not None
        ]
        newest = [
            value
            for value in (failed_newest, stale_newest)
            if value is not None
        ]
        oldest_at = min(timestamps) if timestamps else now
        newest_at = max(newest) if newest else oldest_at
        if oldest_at.tzinfo is None:
            oldest_at = oldest_at.replace(tzinfo=timezone.utc)
        if newest_at.tzinfo is None:
            newest_at = newest_at.replace(tzinfo=timezone.utc)
        age = int((now - oldest_at).total_seconds())
        if failed_count == 0 and age < int(FAILURE_GRACE.total_seconds()):
            return None
        return _signal(
            kind="posthog.cdp_propagation",
            severity="high",
            owner="Analytics",
            title="PostHog CDP propagation jobs failing or stale",
            dedupe_key="posthog.cdp_propagation",
            payload={
                "count": failed_count + stale_count,
                "failed_count": failed_count,
                "stale_count": stale_count,
                "oldest_age_seconds": age,
                "first_event_at": oldest_at.isoformat(),
                "last_event_at": newest_at.isoformat(),
                "stale": age > 7 * 86400,
            },
        )

    rules = (
        ("billing.webhook_failures", webhook_failures),
        ("billing.failed_payments", failed_payments),
        ("billing.past_due", past_due),
        ("billing.dunning_recovery", dunning_recovery),
        ("billing.plan_health", plan_health),
        ("email.delivery", email_delivery),
        ("jobs.stuck", stuck_jobs),
        ("queue.dead_letters", dead_letters),
        ("queue.backlog", queue_backlog),
        ("spend.caps", spend_signals),
        ("ai.fallback_rate", ai_fallback_rate),
        ("domains.unverified", unverified_domains),
        ("capacity.redis", redis_capacity),
        ("credentials.health", credential_health),
        ("analytics.rollup_stale", analytics_rollup_freshness),
        ("synthetic.checks", synthetic_checks),
        ("posthog.cdp_propagation", posthog_cdp_propagation),
    )
    for rule_name, rule in rules:
        try:
            async with db.begin_nested():
                signal_or_signals = await rule()
        except Exception as exc:
            # Rule names and exception classes only: no provider text or PII.
            logger.warning("Admin alert rule %s failed (%s)", rule_name, type(exc).__name__)
            continue
        if isinstance(signal_or_signals, list):
            signals.extend(signal_or_signals)
        elif signal_or_signals:
            signals.append(signal_or_signals)

    return signals


async def evaluate_alerts(
    db: AsyncSession,
    now: datetime | None = None,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Upsert current signals, reopen expired snoozes and auto-resolve clears.

    ``dry_run`` computes the same preview from existing active rows without
    issuing an INSERT/UPDATE/DELETE; the caller must not commit mutations.
    """
    now = now or datetime.now(timezone.utc)
    # Serialize overlapping five-minute evaluations so the SELECT-then-INSERT
    # dedupe path cannot race the partial unique index.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('latexy_admin_alerts'))"))
    signals = await collect_signals(db, now)
    seen: set[str] = set(signal["dedupe_key"] for signal in signals)

    if dry_run:
        active = (
            await db.execute(
                select(models.AdminAlert).where(models.AdminAlert.state.in_(ACTIVE_STATES))
            )
        ).scalars().all()
        active_by_key = {row.dedupe_key: row for row in active}
        would_open = sum(1 for key in seen if key not in active_by_key)
        would_update = sum(1 for key in seen if key in active_by_key)
        would_resolve = sum(
            1
            for row in active
            if row.dedupe_key not in seen
            and not (
                row.state == "snoozed"
                and row.snooze_until
                and row.snooze_until > now
            )
        )
        return {
            "dry_run": True,
            "signals": signals,
            "would_open": would_open,
            "would_update": would_update,
            "would_resolve": would_resolve,
        }

    opened = 0
    updated = 0

    for signal in signals:
        action: str | None = None
        try:
            # One savepoint per signal: a bad row or constraint failure rolls
            # back only that signal instead of aborting the whole evaluation.
            async with db.begin_nested():
                payload = signal.get("payload") or {}
                event_count = payload.get("count")
                last_event_at = payload.get("last_event_at")
                first_event_at = payload.get("first_event_at")
                event_backed = (
                    isinstance(event_count, int)
                    and event_count > 0
                    and isinstance(last_event_at, str)
                    and isinstance(first_event_at, str)
                )
                def _event_time(value: str):
                    try:
                        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
                    except (TypeError, ValueError):
                        return None
                existing = (
                    await db.execute(
                        select(models.AdminAlert).where(
                            models.AdminAlert.dedupe_key == signal["dedupe_key"],
                            models.AdminAlert.state.in_(ACTIVE_STATES),
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    db.add(
                        models.AdminAlert(
                            **signal,
                            state="open",
                            occurrence_count=event_count if event_backed else 1,
                            first_seen_at=(_event_time(first_event_at) if event_backed else None) or now,
                            last_seen_at=(_event_time(last_event_at) if event_backed else None) or now,
                        )
                    )
                    action = "opened"
                else:
                    existing.severity = signal["severity"]
                    existing.owner = signal["owner"]
                    existing.title = signal["title"]
                    existing.payload = signal["payload"]
                    existing.runbook_url = signal["runbook_url"]
                    if event_backed:
                        # Failure signals are backed by durable event rows. Their
                        # occurrence count is the current failed-event count, and
                        # last_seen must be the newest event, not the evaluation
                        # time; otherwise a stale backlog looks like a live alert.
                        existing.occurrence_count = event_count
                        existing.last_seen_at = _event_time(last_event_at) or existing.last_seen_at
                    else:
                        existing.last_seen_at = now
                        existing.occurrence_count = int(existing.occurrence_count or 0) + 1
                    if (
                        existing.state == "snoozed"
                        and existing.snooze_until
                        and existing.snooze_until <= now
                    ):
                        existing.state = "open"
                        existing.snoozed_by = None
                        existing.snoozed_at = None
                        existing.snooze_until = None
                    action = "updated"
                # Flush inside the savepoint so database-level failures are
                # contained to this signal as well.
                await db.flush()
        except Exception as exc:
            logger.warning(
                "Admin alert upsert %s failed (%s)",
                signal["dedupe_key"],
                type(exc).__name__,
            )
            continue
        if action == "opened":
            opened += 1
        elif action == "updated":
            updated += 1

    resolved = 0
    stale = (
        await db.execute(
            select(models.AdminAlert).where(models.AdminAlert.state.in_(ACTIVE_STATES))
        )
    ).scalars().all()
    for row in stale:
        if row.dedupe_key in seen:
            continue
        if row.state == "snoozed" and row.snooze_until and row.snooze_until > now:
            # A flapping condition must not bypass an operator's snooze.
            continue
        try:
            async with db.begin_nested():
                row.state = "resolved"
                row.resolved_at = now
                row.resolution = "auto_clear"
                await db.flush()
        except Exception as exc:
            logger.warning(
                "Admin alert resolution %s failed (%s)",
                row.dedupe_key,
                type(exc).__name__,
            )
            continue
        resolved += 1

    return {"opened": opened, "updated": updated, "resolved": resolved}


async def list_alerts(
    db: AsyncSession,
    *,
    state: str | None = None,
    severity: str | None = None,
    owner: str | None = None,
    kind: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    filters = []
    if state == "active":
        filters.append(models.AdminAlert.state.in_(ACTIVE_STATES))
    elif state:
        filters.append(models.AdminAlert.state == state)
    if severity:
        filters.append(models.AdminAlert.severity == severity)
    if owner:
        filters.append(models.AdminAlert.owner == owner)
    if kind:
        filters.append(models.AdminAlert.kind == kind)
    total = int(
        (
            await db.execute(
                select(func.count(models.AdminAlert.id)).where(*filters)
            )
        ).scalar()
        or 0
    )
    severity_order = case(
        (models.AdminAlert.severity == "critical", 0),
        (models.AdminAlert.severity == "high", 1),
        (models.AdminAlert.severity == "medium", 2),
        (models.AdminAlert.severity == "low", 3),
        else_=4,
    )
    rows = (
        await db.execute(
            select(models.AdminAlert)
            .where(*filters)
            .order_by(severity_order, models.AdminAlert.last_seen_at.desc())
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    return [_alert_row(row) for row in rows], total


async def get_alert(db: AsyncSession, alert_id: str) -> models.AdminAlert:
    row = await db.scalar(
        select(models.AdminAlert).where(models.AdminAlert.id == alert_id).with_for_update()
    )
    if row is None:
        raise KeyError("Alert not found")
    return row


async def acknowledge_alert(
    db: AsyncSession,
    *,
    alert_id: str,
    actor: AdminActor,
    reason: str,
    request: Any = None,
) -> dict[str, Any]:
    row = await get_alert(db, alert_id)
    if row.state == "resolved":
        raise ValueError("Resolved alerts cannot be acknowledged")
    before = {"state": row.state}
    now = datetime.now(timezone.utc)
    row.state = "acknowledged"
    row.acknowledged_by = actor.user_id[:36]
    row.acknowledged_at = now
    row.acknowledgement_note = reason[:1000]
    row.snoozed_by = None
    row.snoozed_at = None
    row.snooze_until = None
    await record_admin_audit(
        db,
        actor=actor,
        action="admin.alert.acknowledge",
        target_type="admin_alert",
        target_id=alert_id,
        reason=reason,
        before=before,
        after={"state": "acknowledged"},
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    return _alert_row(row)


async def snooze_alert(
    db: AsyncSession,
    *,
    alert_id: str,
    actor: AdminActor,
    reason: str,
    minutes: int,
    request: Any = None,
) -> dict[str, Any]:
    if minutes < 5 or minutes > 24 * 60:
        raise ValueError("Snooze must be between 5 and 1440 minutes")
    row = await get_alert(db, alert_id)
    if row.state == "resolved":
        raise ValueError("Resolved alerts cannot be snoozed")
    before = {"state": row.state, "snooze_until": row.snooze_until.isoformat() if row.snooze_until else None}
    now = datetime.now(timezone.utc)
    row.state = "snoozed"
    row.snoozed_by = actor.user_id[:36]
    row.snoozed_at = now
    row.snooze_until = now + timedelta(minutes=minutes)
    await record_admin_audit(
        db,
        actor=actor,
        action="admin.alert.snooze",
        target_type="admin_alert",
        target_id=alert_id,
        reason=reason,
        before=before,
        after={"state": "snoozed", "snooze_until": row.snooze_until.isoformat()},
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    return _alert_row(row)
