"""Admin-only AI routing/fallback telemetry.

The append-only ``llm_call_attempts`` ledger is the source of truth. Only
aggregate dimensions and allowlisted failure classes are read: prompts,
documents, provider error text, API keys and user identifiers are never
selected or returned.

Rows written before ``requested_provider``/``requested_model`` existed are
reported separately as legacy unattributed attempts so the fallback rate is
computed only over attributed attempts and never silently implies "no
fallback" for older rows.
"""

from __future__ import annotations

import math
from datetime import datetime, time, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import PLAN_FAMILY_ALIASES, settings
from ..database import models

LLMCallAttempt = models.LLMCallAttempt

SPARSE_BUCKET_SAMPLES = 5
MAX_BREAKDOWN_GROUPS = 50
DURATION_UNIT = "milliseconds"

ATTRIBUTED_CONDITION = or_(
    LLMCallAttempt.requested_provider.is_not(None),
    LLMCallAttempt.requested_model.is_not(None),
)
LEGACY_UNATTRIBUTED_CONDITION = and_(
    LLMCallAttempt.requested_provider.is_(None),
    LLMCallAttempt.requested_model.is_(None),
)
FALLBACK_CONDITION = LLMCallAttempt.fallback_reason != "none"
ATTRIBUTED_FALLBACK_CONDITION = and_(ATTRIBUTED_CONDITION, FALLBACK_CONDITION)

STATUS_FILTERS = {
    "successes": LLMCallAttempt.status == "success",
    "errors": LLMCallAttempt.status == "error",
    "timeouts": LLMCallAttempt.status == "timeout",
    "cancelled": LLMCallAttempt.status == "cancelled",
}

FALLBACK_REASON_LABELS = {
    "timeout": "Timeout",
    "rate_limit": "Rate limit",
    "connection": "Connection",
    "provider_error": "Provider error",
    "invalid_response": "Invalid response",
    "cancelled": "Cancelled",
    "unknown": "Unknown",
    "model_override": "Model override",
}


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _number(value: Any) -> Optional[float]:
    if value is None:
        return None
    number = float(value)
    return round(number, 3) if math.isfinite(number) else None


def _rate(value: int, total: int) -> float:
    return round(value / total * 100, 2) if total else 0.0


def _normalize_filter(value: Optional[str], limit: int) -> Optional[str]:
    if not value:
        return None
    normalized = value.strip().lower()
    return normalized[:limit] if normalized else None


def _normalize_plan(value: Optional[str]) -> Optional[str]:
    normalized = _normalize_filter(value, 50)
    if normalized is None:
        return None
    return PLAN_FAMILY_ALIASES.get(normalized, normalized)


def _metric_columns() -> list[Any]:
    return [
        func.count().label("attempts"),
        func.count(func.distinct(LLMCallAttempt.run_ref)).label("runs"),
        *[
            func.count().filter(condition).label(name)
            for name, condition in STATUS_FILTERS.items()
        ],
        func.count().filter(ATTRIBUTED_CONDITION).label("attributed_attempts"),
        func.count().filter(LEGACY_UNATTRIBUTED_CONDITION).label("legacy_unattributed_attempts"),
        func.count().filter(FALLBACK_CONDITION).label("fallback_attempts"),
        func.count().filter(ATTRIBUTED_FALLBACK_CONDITION).label("attributed_fallback_attempts"),
    ]


def _summary(row: Any, sparse_threshold: int) -> dict[str, Any]:
    attempts = int(row.attempts or 0)
    attributed = int(row.attributed_attempts or 0)
    legacy = int(row.legacy_unattributed_attempts or 0)
    fallback_attempts = int(row.fallback_attempts or 0)
    attributed_fallback = int(row.attributed_fallback_attempts or 0)
    successes = int(row.successes or 0)
    errors = int(row.errors or 0)
    timeouts = int(row.timeouts or 0)
    cancelled = int(row.cancelled or 0)
    fallback_rate = _rate(attributed_fallback, attributed)
    success_rate = _rate(successes, attempts)
    error_rate = _rate(errors, attempts)
    timeout_rate = _rate(timeouts, attempts)
    failure_rate = _rate(errors + timeouts + cancelled, attempts)
    return {
        "attempts": attempts,
        "runs": int(row.runs or 0),
        "successes": successes,
        "errors": errors,
        "timeouts": timeouts,
        "cancelled": cancelled,
        "attributed_attempts": attributed,
        "legacy_unattributed_attempts": legacy,
        "fallback_attempts": fallback_attempts,
        "attributed_fallback_attempts": attributed_fallback,
        "fallback_rate": fallback_rate,
        "fallback_rate_pct": fallback_rate,
        "success_rate": success_rate,
        "success_rate_pct": success_rate,
        "error_rate": error_rate,
        "error_rate_pct": error_rate,
        "timeout_rate": timeout_rate,
        "timeout_rate_pct": timeout_rate,
        "failure_rate": failure_rate,
        "failure_rate_pct": failure_rate,
        "sparse": attempts < sparse_threshold,
        "sample_status": "insufficient_samples" if attempts < sparse_threshold else "ok",
    }


def _base_filters(
    start: datetime,
    end: datetime,
    plan: Optional[str],
    provider: Optional[str],
    model: Optional[str],
    feature: Optional[str],
) -> tuple[Any, ...]:
    filters: list[Any] = [
        LLMCallAttempt.occurred_at >= start,
        LLMCallAttempt.occurred_at < end,
    ]
    if plan is not None:
        filters.append(LLMCallAttempt.plan == plan)
    if provider is not None:
        filters.append(LLMCallAttempt.provider == provider)
    if model is not None:
        filters.append(LLMCallAttempt.model == model)
    if feature is not None:
        filters.append(LLMCallAttempt.feature == feature)
    return tuple(filters)


def _bucket_labels(
    dimension: str, columns: tuple[Any, ...], row: Any
) -> tuple[str, str, dict[str, Any]]:
    if dimension == "route":
        requested_provider = str(row[0])
        provider = str(row[1])
        value = f"{requested_provider}->{provider}"
        return value, value, {
            "requested_provider": requested_provider,
            "provider": provider,
        }
    if len(columns) == 2:
        provider = str(row[0])
        model = str(row[1])
        return f"{provider}/{model}", f"{provider}/{model}", {
            "provider": provider,
            "model": model,
        }
    value = str(row[0])
    return value, value, {}


async def _dimension_buckets(
    db: AsyncSession,
    dimension: str,
    columns: tuple[Any, ...],
    filters: tuple[Any, ...],
    sparse_threshold: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    total_groups = int(
        (
            await db.execute(
                select(func.count()).select_from(
                    select(*columns).where(*filters).group_by(*columns).subquery()
                )
            )
        ).scalar()
        or 0
    )
    rows = (
        await db.execute(
            select(*columns, *_metric_columns())
            .where(*filters)
            .group_by(*columns)
            .order_by(func.count().desc(), *columns)
            .limit(MAX_BREAKDOWN_GROUPS + 1)
        )
    ).all()
    truncated = len(rows) > MAX_BREAKDOWN_GROUPS
    rows = rows[:MAX_BREAKDOWN_GROUPS]

    buckets: list[dict[str, Any]] = []
    returned_attempts = 0
    for row in rows:
        value, label, extra = _bucket_labels(dimension, columns, row)
        summary = _summary(row, sparse_threshold)
        returned_attempts += summary["attempts"]
        buckets.append(
            {
                "dimension": dimension,
                "value": value,
                "label": label,
                **extra,
                **summary,
            }
        )

    buckets.sort(key=lambda bucket: (-bucket["attempts"], bucket["label"]))
    total_attempts = int(
        (await db.execute(select(func.count()).select_from(LLMCallAttempt).where(*filters))).scalar()
        or 0
    )
    metadata = {
        "groups": total_groups,
        "returned_groups": len(buckets),
        "returned_attempts": returned_attempts,
        "truncated_groups": max(0, total_groups - len(buckets)),
        "truncated_attempts": max(0, total_attempts - returned_attempts),
        "truncated": truncated,
        "max_groups": MAX_BREAKDOWN_GROUPS,
    }
    return buckets, metadata


async def _fallback_reason_rows(
    db: AsyncSession, filters: tuple[Any, ...]
) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            select(
                LLMCallAttempt.fallback_reason,
                func.count().label("attempts"),
                func.count(func.distinct(LLMCallAttempt.run_ref)).label("runs"),
            )
            .where(*filters, FALLBACK_CONDITION)
            .group_by(LLMCallAttempt.fallback_reason)
            .order_by(func.count().desc(), LLMCallAttempt.fallback_reason)
        )
    ).all()
    total_fallback = sum(int(row.attempts or 0) for row in rows)
    total_attempts = int(
        (await db.execute(select(func.count()).select_from(LLMCallAttempt).where(*filters))).scalar()
        or 0
    )
    return [
        {
            "reason": str(row.fallback_reason),
            "label": FALLBACK_REASON_LABELS.get(str(row.fallback_reason), "Other"),
            "attempts": int(row.attempts or 0),
            "runs": int(row.runs or 0),
            "share_pct": _rate(int(row.attempts or 0), total_fallback),
            "share_of_attempts_pct": _rate(int(row.attempts or 0), total_attempts),
        }
        for row in rows
    ]


async def _missing_dimensions(
    db: AsyncSession, filters: tuple[Any, ...]
) -> dict[str, int]:
    row = (
        await db.execute(
            select(
                func.count()
                .filter(LLMCallAttempt.provider == "unknown")
                .label("provider"),
                func.count()
                .filter(
                    or_(
                        LLMCallAttempt.provider == "unknown",
                        LLMCallAttempt.model == "unknown",
                    )
                )
                .label("model"),
                func.count()
                .filter(LLMCallAttempt.feature == "unknown")
                .label("feature"),
                func.count()
                .filter(LLMCallAttempt.plan == "unknown")
                .label("plan"),
                func.count()
                .filter(
                    or_(
                        LLMCallAttempt.requested_provider.is_(None),
                        LLMCallAttempt.requested_provider == "unknown",
                    )
                )
                .label("requested_provider"),
                func.count()
                .filter(
                    or_(
                        LLMCallAttempt.requested_model.is_(None),
                        LLMCallAttempt.requested_model == "unknown",
                    )
                )
                .label("requested_model"),
                func.count()
                .filter(LEGACY_UNATTRIBUTED_CONDITION)
                .label("legacy_unattributed"),
            ).where(*filters)
        )
    ).one()
    return {
        "provider": int(row.provider or 0),
        "model": int(row.model or 0),
        "feature": int(row.feature or 0),
        "plan": int(row.plan or 0),
        "requested_provider": int(row.requested_provider or 0),
        "requested_model": int(row.requested_model or 0),
        "legacy_unattributed": int(row.legacy_unattributed or 0),
    }


def alert_metadata() -> dict[str, Any]:
    """Static metadata for the existing admin alert rule (no secrets)."""
    return {
        "kind": "ai.fallback_rate",
        "signal": "ai.fallback_rate",
        "owner": "Platform",
        "dedupe_key": "ai.fallback_rate",
        "threshold_pct": float(settings.AI_FALLBACK_ALERT_THRESHOLD_PCT),
        "min_attempts": int(settings.AI_FALLBACK_ALERT_MIN_ATTEMPTS),
        "window_hours": int(settings.AI_FALLBACK_ALERT_WINDOW_HOURS),
        "schedule_minutes": 5,
        "uses_existing_alert_schedule": True,
        "auto_disable": False,
        "auto_disable_providers": False,
    }


async def ai_fallbacks_snapshot(
    db: AsyncSession,
    *,
    days: int = 30,
    plan: Optional[str] = None,
    feature: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    sparse_threshold: int = SPARSE_BUCKET_SAMPLES,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return aggregate fallback rate, routing dimensions and reconciliation."""
    days = max(1, min(int(days), 365))
    sparse_threshold = max(1, min(int(sparse_threshold), 1000))
    now = _utc(now)
    today = now.date()
    start_day = today - timedelta(days=days - 1)
    start_at = datetime.combine(start_day, time.min, tzinfo=timezone.utc)
    end_at = datetime.combine(today + timedelta(days=1), time.min, tzinfo=timezone.utc)

    plan_filter = _normalize_plan(plan)
    feature_filter = _normalize_filter(feature, 120)
    provider_filter = _normalize_filter(provider, 64)
    model_filter = _normalize_filter(model, 160)
    filters = _base_filters(
        start_at,
        end_at,
        plan_filter,
        provider_filter,
        model_filter,
        feature_filter,
    )

    overall_row = (await db.execute(select(*_metric_columns()).where(*filters))).one()
    overall = _summary(overall_row, sparse_threshold)
    overall["legacy_unattributed"] = overall["legacy_unattributed_attempts"]

    dimensions: tuple[tuple[str, tuple[Any, ...]], ...] = (
        ("provider", (LLMCallAttempt.provider,)),
        ("model", (LLMCallAttempt.provider, LLMCallAttempt.model)),
        ("feature", (LLMCallAttempt.feature,)),
        ("requested_model", (func.coalesce(LLMCallAttempt.requested_model, "unknown"),)),
        (
            "route",
            (
                func.coalesce(LLMCallAttempt.requested_provider, "unknown"),
                LLMCallAttempt.provider,
            ),
        ),
    )
    buckets: dict[str, list[dict[str, Any]]] = {}
    cardinality: dict[str, dict[str, Any]] = {}
    for dimension, columns in dimensions:
        dimension_rows, metadata = await _dimension_buckets(
            db, dimension, columns, filters, sparse_threshold
        )
        buckets[dimension] = dimension_rows
        cardinality[dimension] = metadata

    # Route labels read "requested->actual"; add a bounded route classification.
    for bucket in buckets["route"]:
        requested_side = bucket["requested_provider"]
        actual_side = bucket["provider"]
        bucket["route_kind"] = (
            "legacy_unattributed"
            if requested_side == "unknown"
            else ("direct" if requested_side == actual_side else "provider_fallback")
        )

    fallback_reasons = await _fallback_reason_rows(db, filters)
    missing_dimensions = await _missing_dimensions(db, filters)

    fallback_reason_attempts = sum(row["attempts"] for row in fallback_reasons)
    dimension_attempts = {
        dimension: cardinality[dimension]["returned_attempts"]
        + cardinality[dimension]["truncated_attempts"]
        for dimension in buckets
    }
    dimension_reconciled = {
        dimension: (
            cardinality[dimension]["returned_attempts"]
            + cardinality[dimension]["truncated_attempts"]
            == overall["attempts"]
        )
        for dimension in buckets
    }
    alerts = alert_metadata()

    return {
        "days": days,
        "window": {"start": start_at.isoformat(), "end": end_at.isoformat()},
        "filters": {
            "plan": plan_filter,
            "feature": feature_filter,
            "provider": provider_filter,
            "model": model_filter,
        },
        "duration_unit": DURATION_UNIT,
        "sparse_threshold": sparse_threshold,
        "max_groups": MAX_BREAKDOWN_GROUPS,
        "overall": overall,
        "by_provider": buckets["provider"],
        "by_model": buckets["model"],
        "by_feature": buckets["feature"],
        "by_requested_model": buckets["requested_model"],
        "by_route": buckets["route"],
        "fallback_reasons": fallback_reasons,
        "missing_dimensions": missing_dimensions,
        "cardinality": cardinality,
        "totals": {
            "attempts": overall["attempts"],
            "runs": overall["runs"],
            "attributed_attempts": overall["attributed_attempts"],
            "legacy_unattributed_attempts": overall["legacy_unattributed_attempts"],
            "fallback_attempts": overall["fallback_attempts"],
            "attributed_fallback_attempts": overall["attributed_fallback_attempts"],
            "successes": overall["successes"],
            "errors": overall["errors"],
            "timeouts": overall["timeouts"],
            "cancelled": overall["cancelled"],
        },
        "reconciliation": {
            "total_attempts": overall["attempts"],
            "attributed_attempts": overall["attributed_attempts"],
            "legacy_unattributed_attempts": overall["legacy_unattributed_attempts"],
            "attributed_reconcile": (
                overall["attributed_attempts"] + overall["legacy_unattributed_attempts"]
                == overall["attempts"]
            ),
            "fallback_attempts": overall["fallback_attempts"],
            "attributed_fallback_attempts": overall["attributed_fallback_attempts"],
            "fallback_reason_attempts": fallback_reason_attempts,
            "fallback_reasons_reconcile": fallback_reason_attempts == overall["fallback_attempts"],
            "dimension_attempts": dimension_attempts,
            "dimension_reconciled": dimension_reconciled,
            "all_dimensions_reconcile": all(dimension_reconciled.values()),
            "note": (
                "Each attempt belongs to exactly one provider, model, feature, "
                "requested_model and route bucket. Truncated high-cardinality groups "
                "are counted in truncated_attempts so totals still reconcile. The "
                "fallback rate denominator excludes legacy unattributed rows."
            ),
        },
        "suppression": {
            "minimum_group_size": sparse_threshold,
            "user_dimension_included": False,
            "user_suppression_applicable": False,
            "suppressed_groups": 0,
            "rule": (
                "The ledger stores no user dimension, so distinct-user suppression "
                "cannot be applied; responses are aggregate-only and groups below "
                "the sample threshold are explicitly marked sparse."
            ),
        },
        "privacy": {
            "aggregate_only": True,
            "per_user_rows": False,
            "per_row_records": False,
            "content_fields_read": [],
            "fields_excluded": [
                "prompts",
                "documents and LaTeX",
                "job descriptions",
                "raw provider errors",
                "API keys and provider key names",
                "user identifiers",
                "run references",
            ],
        },
        "alert": alerts,
        "alert_metadata": alerts,
        "generated_at": now.isoformat(),
    }


async def ai_fallback_alert_signal(
    db: AsyncSession,
    now: datetime,
) -> dict[str, Any] | None:
    """Return the aggregate-only ``ai.fallback_rate`` alert signal.

    Evaluated by the existing five-minute admin alert schedule. A signal is
    emitted only when attributed attempts meet the minimum sample and the
    fallback share reaches the configured threshold. No provider is disabled
    and no raw error/user content enters the payload.
    """
    now = _utc(now)
    threshold_pct = float(settings.AI_FALLBACK_ALERT_THRESHOLD_PCT)
    min_attempts = int(settings.AI_FALLBACK_ALERT_MIN_ATTEMPTS)
    window_hours = int(settings.AI_FALLBACK_ALERT_WINDOW_HOURS)
    window_start = now - timedelta(hours=window_hours)
    row = (
        await db.execute(
            select(
                func.count().filter(ATTRIBUTED_CONDITION).label("attributed_attempts"),
                func.count().filter(LEGACY_UNATTRIBUTED_CONDITION).label("legacy_attempts"),
                func.count().filter(ATTRIBUTED_FALLBACK_CONDITION).label("fallback_attempts"),
            ).where(
                LLMCallAttempt.occurred_at >= window_start,
                LLMCallAttempt.occurred_at <= now,
            )
        )
    ).one()
    attributed = int(row.attributed_attempts or 0)
    fallbacks = int(row.fallback_attempts or 0)
    legacy = int(row.legacy_attempts or 0)
    if attributed < min_attempts:
        return None
    rate = round(fallbacks / attributed * 100, 2) if attributed else 0.0
    if rate < threshold_pct:
        return None
    return {
        "kind": "ai.fallback_rate",
        "severity": "high" if threshold_pct > 0 and rate >= threshold_pct * 2 else "medium",
        "owner": "Platform",
        "title": "AI provider fallback rate elevated",
        "dedupe_key": "ai.fallback_rate",
        "payload": {
            "window_hours": window_hours,
            "window_start": window_start.isoformat(),
            "window_end": now.isoformat(),
            "fallback_rate_pct": rate,
            "threshold_pct": threshold_pct,
            "attributed_attempts": attributed,
            "fallback_attempts": fallbacks,
            "legacy_unattributed_attempts": legacy,
            "min_attempts": min_attempts,
            "auto_disable_providers": False,
        },
        "runbook_url": (
            "https://github.com/sanskarpan/Latexy/blob/main/docs/ADMIN_CONTROL_ROOM.md"
        ),
    }


# Alias for callers/tests that name the collector explicitly.
collect_ai_fallback_signal = ai_fallback_alert_signal
