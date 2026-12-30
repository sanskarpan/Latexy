"""Admin-only prompt-version performance and A/B comparison report.

Only bounded prompt identifiers/versions, aggregate dimensions, latency,
outcome classes, token counts and costs from ``llm_call_attempts`` are read.
Prompt text, messages, documents, raw provider errors, API keys and user
identifiers are never selected or returned.

Cost uses the recorded ``cost_usd`` when present; otherwise the existing
pricing book from ``admin_ai_cost_service`` estimates it from recorded token
counts and marks the rollup as estimated, with unpriced models surfaced as
``unknown_pricing``.
"""

from __future__ import annotations

import csv
import io
import math
from datetime import datetime, time, timedelta, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import PLAN_FAMILY_ALIASES
from ..database import models
from .admin_ai_cost_service import _pricing_book

LLMCallAttempt = models.LLMCallAttempt

SPARSE_BUCKET_SAMPLES = 5
DURATION_UNIT = "milliseconds"
CSV_COLUMNS = (
    "prompt_id",
    "prompt_version",
    "attempts",
    "successes",
    "errors",
    "timeouts",
    "success_rate_pct",
    "p50_ms",
    "p95_ms",
    "mean_ms",
    "tokens",
    "cost_usd",
    "estimated",
    "unknown_pricing",
    "sparse",
)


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


def _status_columns() -> list[Any]:
    return [
        func.count().label("attempts"),
        func.count(func.distinct(LLMCallAttempt.run_ref)).label("runs"),
        func.count().filter(LLMCallAttempt.status == "success").label("successes"),
        func.count().filter(LLMCallAttempt.status == "error").label("errors"),
        func.count().filter(LLMCallAttempt.status == "timeout").label("timeouts"),
        func.count().filter(LLMCallAttempt.status == "cancelled").label("cancelled"),
        func.count(LLMCallAttempt.latency_ms).label("latency_samples"),
        func.percentile_cont(0.5).within_group(LLMCallAttempt.latency_ms).label("p50"),
        func.percentile_cont(0.95).within_group(LLMCallAttempt.latency_ms).label("p95"),
        func.avg(LLMCallAttempt.latency_ms).label("mean"),
        func.sum(func.coalesce(LLMCallAttempt.input_tokens, 0)).label("input_tokens"),
        func.sum(func.coalesce(LLMCallAttempt.output_tokens, 0)).label("output_tokens"),
        func.sum(func.coalesce(LLMCallAttempt.cost_usd, 0)).label("recorded_cost_usd"),
        func.count(LLMCallAttempt.cost_usd).label("recorded_cost_attempts"),
    ]


def _base_filters(
    start: datetime,
    end: datetime,
    *,
    plan: Optional[str],
    feature: Optional[str],
    provider: Optional[str],
    model: Optional[str],
    prompt_id: Optional[str],
    version: Optional[str],
) -> tuple[Any, ...]:
    filters: list[Any] = [
        LLMCallAttempt.occurred_at >= start,
        LLMCallAttempt.occurred_at < end,
    ]
    if plan is not None:
        filters.append(LLMCallAttempt.plan == plan)
    if feature is not None:
        filters.append(LLMCallAttempt.feature == feature)
    if provider is not None:
        filters.append(LLMCallAttempt.provider == provider)
    if model is not None:
        filters.append(LLMCallAttempt.model == model)
    if prompt_id is not None:
        filters.append(LLMCallAttempt.prompt_id == prompt_id)
    if version is not None:
        filters.append(LLMCallAttempt.prompt_version == version)
    return tuple(filters)


def _empty_cost() -> dict[str, Any]:
    return {
        "estimated_cost_usd": 0.0,
        "estimated_cost_attempts": 0,
        "unknown_pricing_attempts": 0,
    }


async def _cost_estimates(
    db: AsyncSession,
    filters: tuple[Any, ...],
    *,
    group_by_prompt: bool,
) -> dict[tuple[str, str] | None, dict[str, Any]]:
    pricing = _pricing_book()
    token_sum = func.coalesce(LLMCallAttempt.input_tokens, 0) + func.coalesce(
        LLMCallAttempt.output_tokens, 0
    )
    columns: list[Any] = []
    group_columns: list[Any] = []
    if group_by_prompt:
        columns.extend([LLMCallAttempt.prompt_id, LLMCallAttempt.prompt_version])
        group_columns.extend([LLMCallAttempt.prompt_id, LLMCallAttempt.prompt_version])
    columns.extend(
        [
            LLMCallAttempt.provider,
            LLMCallAttempt.model,
            func.count().filter(LLMCallAttempt.cost_usd.is_(None)).label("missing_cost_attempts"),
            func.count()
            .filter(and_(LLMCallAttempt.cost_usd.is_(None), token_sum > 0))
            .label("missing_with_tokens"),
            func.count()
            .filter(and_(LLMCallAttempt.cost_usd.is_(None), token_sum == 0))
            .label("missing_without_tokens"),
            func.sum(
                case(
                    (LLMCallAttempt.cost_usd.is_(None), func.coalesce(LLMCallAttempt.input_tokens, 0)),
                    else_=0,
                )
            ).label("missing_input_tokens"),
            func.sum(
                case(
                    (LLMCallAttempt.cost_usd.is_(None), func.coalesce(LLMCallAttempt.output_tokens, 0)),
                    else_=0,
                )
            ).label("missing_output_tokens"),
        ]
    )
    group_columns.extend([LLMCallAttempt.provider, LLMCallAttempt.model])
    rows = (
        await db.execute(
            select(*columns).where(*filters).group_by(*group_columns)
        )
    ).all()
    estimates: dict[tuple[str, str] | None, dict[str, Any]] = {}
    for row in rows:
        key = (str(row.prompt_id), str(row.prompt_version)) if group_by_prompt else None
        bucket = estimates.setdefault(key, _empty_cost())
        missing_with_tokens = int(row.missing_with_tokens or 0)
        # Attempts recorded without token usage (for example a timeout before
        # any provider response) carry no priceable usage. They must not be
        # flagged as unknown_pricing or estimated; only attempts with recorded
        # tokens and an unpriced provider/model are unknown pricing.
        if missing_with_tokens == 0:
            continue
        provider = str(row.provider or "unknown")
        model = str(row.model or "unknown")
        quote = pricing.quote(provider, model)
        input_tokens = int(row.missing_input_tokens or 0)
        output_tokens = int(row.missing_output_tokens or 0)
        if input_tokens or output_tokens:
            estimated = (
                input_tokens * quote.input_per_million
                + output_tokens * quote.output_per_million
            ) / 1_000_000
        else:
            estimated = 0.0
        bucket["estimated_cost_usd"] += estimated
        bucket["estimated_cost_attempts"] += missing_with_tokens
        if not quote.known:
            bucket["unknown_pricing_attempts"] += missing_with_tokens
    for bucket in estimates.values():
        bucket["estimated_cost_usd"] = round(bucket["estimated_cost_usd"], 6)
    return estimates


def _summary(
    row: Any,
    cost: Mapping[str, Any] | None,
    sparse_threshold: int,
) -> dict[str, Any]:
    attempts = int(row.attempts or 0)
    successes = int(row.successes or 0)
    errors = int(row.errors or 0)
    timeouts = int(row.timeouts or 0)
    cancelled = int(row.cancelled or 0)
    input_tokens = int(row.input_tokens or 0)
    output_tokens = int(row.output_tokens or 0)
    recorded_cost_attempts = int(row.recorded_cost_attempts or 0)
    recorded_cost_usd = float(row.recorded_cost_usd or 0.0)
    cost_data = dict(cost or _empty_cost())
    estimated_cost_attempts = int(cost_data.get("estimated_cost_attempts") or 0)
    unknown_pricing_attempts = int(cost_data.get("unknown_pricing_attempts") or 0)
    estimated_cost_usd = float(cost_data.get("estimated_cost_usd") or 0.0)
    total_cost_usd = round(recorded_cost_usd + estimated_cost_usd, 6)
    estimated = bool(estimated_cost_attempts or unknown_pricing_attempts)
    if unknown_pricing_attempts:
        pricing_status = "unknown_pricing" if recorded_cost_attempts == 0 else "mixed_unknown_pricing"
    elif estimated_cost_attempts and recorded_cost_attempts:
        pricing_status = "mixed_recorded_and_estimated"
    elif estimated_cost_attempts:
        pricing_status = "estimated"
    elif recorded_cost_attempts:
        pricing_status = "recorded_usage"
    else:
        pricing_status = "no_cost_data"
    success_rate = _rate(successes, attempts)
    error_rate = _rate(errors, attempts)
    timeout_rate = _rate(timeouts, attempts)
    failure_rate = _rate(errors + timeouts + cancelled, attempts)
    return {
        "attempts": attempts,
        "volume": attempts,
        "runs": int(row.runs or 0),
        "successes": successes,
        "errors": errors,
        "timeouts": timeouts,
        "cancelled": cancelled,
        "success_rate": success_rate,
        "success_rate_pct": success_rate,
        "error_rate": error_rate,
        "error_rate_pct": error_rate,
        "timeout_rate": timeout_rate,
        "timeout_rate_pct": timeout_rate,
        "failure_rate": failure_rate,
        "failure_rate_pct": failure_rate,
        "latency_samples": int(row.latency_samples or 0),
        "p50_ms": _number(row.p50),
        "p95_ms": _number(row.p95),
        "mean_ms": _number(row.mean),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "tokens": input_tokens + output_tokens,
        "cost_usd": total_cost_usd,
        "recorded_cost_usd": round(recorded_cost_usd, 6),
        "estimated_cost_usd": round(estimated_cost_usd, 6),
        "recorded_cost_attempts": recorded_cost_attempts,
        "estimated_cost_attempts": estimated_cost_attempts,
        "unknown_pricing_attempts": unknown_pricing_attempts,
        "estimated": estimated,
        "unknown_pricing": unknown_pricing_attempts > 0,
        "pricing_status": pricing_status,
        "sparse": attempts < sparse_threshold,
        "sample_status": "insufficient_samples" if attempts < sparse_threshold else "ok",
    }


def _empty_version_summary(version: str, prompt_id: Optional[str]) -> dict[str, Any]:
    zero_row = {
        "attempts": 0,
        "runs": 0,
        "successes": 0,
        "errors": 0,
        "timeouts": 0,
        "cancelled": 0,
        "latency_samples": 0,
        "p50": None,
        "p95": None,
        "mean": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "recorded_cost_usd": 0,
        "recorded_cost_attempts": 0,
    }

    class _Row:
        def __getattr__(self, name: str) -> Any:
            return zero_row.get(name)

    summary = _summary(_Row(), _empty_cost(), SPARSE_BUCKET_SAMPLES)
    summary.update(
        {
            "prompt_id": prompt_id or "unknown",
            "prompt_version": version,
            "found": False,
        }
    )
    return summary


def _delta(a: Mapping[str, Any], b: Mapping[str, Any], key: str, digits: int = 2) -> Optional[float]:
    left = a.get(key)
    right = b.get(key)
    if left is None or right is None:
        return None
    return round(float(right) - float(left), digits)


async def _single_version_summary(
    db: AsyncSession,
    filters: tuple[Any, ...],
    *,
    version: str,
    prompt_id: Optional[str],
    sparse_threshold: int,
) -> dict[str, Any]:
    version_filters = (*filters, LLMCallAttempt.prompt_version == version)
    row = (await db.execute(select(*_status_columns()).where(*version_filters))).one()
    estimates = await _cost_estimates(db, version_filters, group_by_prompt=False)
    if int(row.attempts or 0) == 0:
        return _empty_version_summary(version, prompt_id)
    summary = _summary(row, estimates.get(None), sparse_threshold)
    summary.update(
        {
            "prompt_id": prompt_id or "unknown",
            "prompt_version": version,
            "found": True,
        }
    )
    return summary


async def prompt_versions_snapshot(
    db: AsyncSession,
    *,
    days: int = 30,
    prompt_id: Optional[str] = None,
    version: Optional[str] = None,
    feature: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    version_a: Optional[str] = None,
    version_b: Optional[str] = None,
    plan: Optional[str] = None,
    sparse_threshold: int = SPARSE_BUCKET_SAMPLES,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return prompt version rollups, missing-version counts and A/B deltas."""
    days = max(1, min(int(days), 365))
    sparse_threshold = max(1, min(int(sparse_threshold), 1000))
    prompt_id_filter = _normalize_filter(prompt_id, 64)
    version_filter = _normalize_filter(version, 32)
    feature_filter = _normalize_filter(feature, 120)
    provider_filter = _normalize_filter(provider, 64)
    model_filter = _normalize_filter(model, 160)
    plan_filter = _normalize_plan(plan)
    version_a_filter = _normalize_filter(version_a, 32)
    version_b_filter = _normalize_filter(version_b, 32)
    if bool(version_a_filter) != bool(version_b_filter):
        raise ValueError("version_a and version_b must be provided together")
    if version_a_filter and version_b_filter and not prompt_id_filter:
        raise ValueError("prompt_id is required when comparing prompt versions")

    now = _utc(now)
    today = now.date()
    start_day = today - timedelta(days=days - 1)
    start_at = datetime.combine(start_day, time.min, tzinfo=timezone.utc)
    end_at = datetime.combine(today + timedelta(days=1), time.min, tzinfo=timezone.utc)
    filters = _base_filters(
        start_at,
        end_at,
        plan=plan_filter,
        feature=feature_filter,
        provider=provider_filter,
        model=model_filter,
        prompt_id=prompt_id_filter,
        version=version_filter,
    )

    rows = (
        await db.execute(
            select(
                LLMCallAttempt.prompt_id,
                LLMCallAttempt.prompt_version,
                *_status_columns(),
            )
            .where(*filters)
            .group_by(LLMCallAttempt.prompt_id, LLMCallAttempt.prompt_version)
        )
    ).all()
    estimates = await _cost_estimates(db, filters, group_by_prompt=True)

    rollups: list[dict[str, Any]] = []
    for row in rows:
        key = (str(row.prompt_id or "unknown"), str(row.prompt_version or "unknown"))
        summary = _summary(row, estimates.get(key), sparse_threshold)
        rollups.append(
            {
                "prompt_id": key[0],
                "prompt_version": key[1],
                **summary,
            }
        )
    rollups.sort(key=lambda item: (-item["attempts"], item["prompt_id"], item["prompt_version"]))

    overall_row = (await db.execute(select(*_status_columns()).where(*filters))).one()
    overall_estimates = await _cost_estimates(db, filters, group_by_prompt=False)
    overall = _summary(overall_row, overall_estimates.get(None), sparse_threshold)
    overall["volume"] = overall["attempts"]

    missing_row = (
        await db.execute(
            select(
                func.count()
                .filter(
                    or_(
                        LLMCallAttempt.prompt_id.is_(None),
                        LLMCallAttempt.prompt_id == "unknown",
                    )
                )
                .label("missing_prompt_id"),
                func.count()
                .filter(
                    or_(
                        LLMCallAttempt.prompt_version.is_(None),
                        LLMCallAttempt.prompt_version == "unknown",
                    )
                )
                .label("missing_prompt_version"),
                func.count()
                .filter(
                    or_(
                        LLMCallAttempt.prompt_id.is_(None),
                        LLMCallAttempt.prompt_id == "unknown",
                        LLMCallAttempt.prompt_version.is_(None),
                        LLMCallAttempt.prompt_version == "unknown",
                    )
                )
                .label("total"),
            ).where(*filters)
        )
    ).one()
    unknown_bucket_attempts = sum(
        item["attempts"]
        for item in rollups
        if item["prompt_id"] == "unknown" or item["prompt_version"] == "unknown"
    )
    missing_versions = {
        "prompt_id": int(missing_row.missing_prompt_id or 0),
        "prompt_version": int(missing_row.missing_prompt_version or 0),
        "total": int(missing_row.total or 0),
        "unknown_bucket_attempts": unknown_bucket_attempts,
        "has_unknown_bucket": unknown_bucket_attempts > 0,
        "unknown_bucket": {
            "prompt_id": "unknown",
            "prompt_version": "unknown",
        },
    }

    ab_comparison: dict[str, Any] | None = None
    if version_a_filter and version_b_filter:
        a_summary = await _single_version_summary(
            db,
            filters,
            version=version_a_filter,
            prompt_id=prompt_id_filter,
            sparse_threshold=sparse_threshold,
        )
        b_summary = await _single_version_summary(
            db,
            filters,
            version=version_b_filter,
            prompt_id=prompt_id_filter,
            sparse_threshold=sparse_threshold,
        )
        deltas = {
            key: _delta(a_summary, b_summary, key, 6 if "cost" in key or "tokens" in key else 2)
            for key in (
                "attempts",
                "volume",
                "success_rate_pct",
                "error_rate_pct",
                "timeout_rate_pct",
                "failure_rate_pct",
                "p50_ms",
                "p95_ms",
                "mean_ms",
                "input_tokens",
                "output_tokens",
                "tokens",
                "cost_usd",
            )
        }
        ab_comparison = {
            "version_a": version_a_filter,
            "version_b": version_b_filter,
            "a": a_summary,
            "b": b_summary,
            "deltas": deltas,
            "comparable": bool(a_summary["found"] and b_summary["found"]),
        }

    version_attempts = sum(item["attempts"] for item in rollups)
    version_sparse_groups = sum(1 for item in rollups if item["sparse"])
    return {
        "days": days,
        "window": {"start": start_at.isoformat(), "end": end_at.isoformat()},
        "filters": {
            "prompt_id": prompt_id_filter,
            "version": version_filter,
            "feature": feature_filter,
            "provider": provider_filter,
            "model": model_filter,
            "plan": plan_filter,
            "version_a": version_a_filter,
            "version_b": version_b_filter,
        },
        "duration_unit": DURATION_UNIT,
        "sparse_threshold": sparse_threshold,
        "overall": overall,
        "by_version": rollups,
        "versions": rollups,
        "version_rollups": rollups,
        "prompt_ids": sorted({item["prompt_id"] for item in rollups}),
        "ab_comparison": ab_comparison,
        "comparison": ab_comparison,
        "ab": ab_comparison,
        "version_comparison": ab_comparison,
        "ab_deltas": ab_comparison["deltas"] if ab_comparison else None,
        "missing_versions": missing_versions,
        "totals": {
            "attempts": overall["attempts"],
            "versions": len(rollups),
            "missing_version_attempts": missing_versions["total"],
            "tokens": overall["tokens"],
            "cost_usd": overall["cost_usd"],
            "unknown_pricing_attempts": overall["unknown_pricing_attempts"],
        },
        "reconciliation": {
            "total_attempts": overall["attempts"],
            "version_attempts": version_attempts,
            "versions_reconcile": version_attempts == overall["attempts"],
            "latency_samples": sum(item["latency_samples"] for item in rollups),
            "overall_latency_samples": overall["latency_samples"],
            "latency_samples_reconcile": (
                sum(item["latency_samples"] for item in rollups) == overall["latency_samples"]
            ),
            "missing_versions": missing_versions["total"],
            "unknown_bucket_attempts": missing_versions["unknown_bucket_attempts"],
            "sparse_groups": version_sparse_groups,
            "note": (
                "Each attempt belongs to exactly one prompt_id/prompt_version bucket; "
                "missing prompt metadata remains visible in the unknown bucket. Cost "
                "uses recorded cost_usd when present and otherwise the pricing book "
                "estimate, flagged as estimated/unknown_pricing."
            ),
        },
        "privacy": {
            "aggregate_only": True,
            "per_user_rows": False,
            "per_row_records": False,
            "prompt_text_stored": False,
            "content_fields_read": [],
            "fields_excluded": [
                "prompts and messages",
                "prompt text",
                "documents and LaTeX",
                "job descriptions",
                "raw provider errors",
                "API keys and provider key names",
                "user identifiers",
                "run references",
            ],
        },
        "generated_at": now.isoformat(),
    }


def _safe_csv_cell(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


def prompt_versions_to_csv(snapshot: Mapping[str, Any]) -> str:
    """Render aggregate prompt-version rollups as formula-safe CSV."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for row in snapshot.get("by_version") or []:
        writer.writerow([_safe_csv_cell(row.get(column)) for column in CSV_COLUMNS])
    return buffer.getvalue()
