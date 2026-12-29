"""Admin-only ATS industry keyword coverage report (#2145).

The report reads bounded classification keys from ``optimizations`` (industry,
profile, score, plan, timestamp) and count-only keyword telemetry from
``usage_analytics`` (action ``ats_keyword_coverage``). It never selects or
returns resume text, job-description text, job-description keywords, prompts,
change payloads or identities.

Keyword telemetry is written as aggregate counts only: industry key, profile
key, keyword hit/miss/total integers, whether a job description was present,
and the source. Keyword strings and document text are never stored.

Suppression
-----------
A row with 1-4 distinct users in either its analyses cohort or its keyword
sample cohort is suppressed: its numeric metrics are withheld and the row is
reported as ``insufficient_sample``. A row with no keyword events is labelled
``not_instrumented`` so historical data is explicit rather than shown as a
zero hit rate. If any breakdown cohort is suppressed, report totals are
withheld too so the hidden cohort cannot be recovered by subtraction. Zero is
always safe to publish; catalog rows with no usage show ``no_analyses``.
"""

from __future__ import annotations

import inspect
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logging import get_logger
from ..database import models
from .admin_ats_score_service import (
    BUCKETS,
    MAX_RANGE_DAYS,
    MIN_GROUP_USERS,
    _filtered_industries,
    _filtered_profiles,
    _filtered_plans,
    _pct,
    _resolve_range,
    normalize_plan,
)
from .analytics_definitions import cohort_context, exclude_internal_event, exclude_internal_user
from .ats_score_dimensions import UNKNOWN, normalize_industry, normalize_profile, normalize_score
from .industry_ats_profiles import INDUSTRY_PROFILES
from .optimization_personas import PERSONAS, VALID_PERSONA_KEYS

logger = get_logger(__name__)

Optimization = models.Optimization
UsageAnalytics = models.UsageAnalytics
User = models.User

ATS_KEYWORD_COVERAGE_ACTION = "ats_keyword_coverage"
ATS_KEYWORD_COVERAGE_RESOURCE_TYPE = "ats_keyword_coverage"
KEYWORD_COVERAGE_SOURCES: tuple[str, ...] = ("optimization", "ats_score")

MIN_KEYWORD_RUNS = 5
MAX_EVENT_ROWS = 200_000
MAX_KEYWORD_COUNT = 1_000_000

UNKNOWN_LABEL = "Unknown / unmapped"


def _round(value: float | None) -> Optional[float]:
    return round(float(value), 2) if value is not None else None


def count_profile_keyword_hits(text: str | None, industry_key: str | None) -> tuple[int, int]:
    """Return ``(hits, total)`` for one industry profile against resume text.

    Only counts are returned; keyword strings are discarded immediately and are
    never stored or logged.
    """

    key = normalize_industry(industry_key)
    if key is None:
        return 0, 0
    keywords = INDUSTRY_PROFILES.get(key, {}).get("keywords") or {}
    total = len(keywords)
    if total == 0 or not isinstance(text, str) or not text:
        return 0, total
    lowered = text.lower()
    hits = 0
    for keyword in keywords:
        pattern = rf"(?<![a-z0-9]){re.escape(str(keyword).lower())}(?![a-z0-9])"
        if re.search(pattern, lowered):
            hits += 1
    return min(hits, total), total


def _coerce_count(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > MAX_KEYWORD_COUNT:
        return None
    return value


def build_keyword_coverage_metadata(
    *,
    industry: Any,
    profile: Any,
    keyword_hits: Any,
    keyword_total: Any,
    has_job_description: Any,
    source: Any,
) -> dict[str, Any] | None:
    """Build the exact allowlisted count-only event payload, or ``None``."""

    if not isinstance(source, str) or source not in KEYWORD_COVERAGE_SOURCES:
        return None
    total = _coerce_count(keyword_total)
    if total is None:
        return None
    hits_raw = _coerce_count(keyword_hits)
    hits = 0 if hits_raw is None else min(hits_raw, total)
    return {
        "industry": normalize_industry(industry) or UNKNOWN,
        "profile": normalize_profile(profile) or UNKNOWN,
        "keyword_hits": hits,
        "keyword_total": total,
        "keyword_misses": total - hits,
        "has_job_description": bool(has_job_description) if isinstance(has_job_description, bool) else False,
        "source": source,
    }


async def record_keyword_coverage_event(
    db: AsyncSession,
    *,
    user_id: str | None,
    industry: Any,
    profile: Any,
    keyword_hits: int,
    keyword_total: int,
    has_job_description: bool,
    source: str,
    commit: bool = True,
) -> bool:
    """Persist one count-only keyword coverage event; analytics never blocks work.

    Callers on a transaction path (``record_optimization``) pass
    ``commit=False`` so the event shares the existing commit. No raw document
    text, keyword names, IP address or user agent is accepted or stored.
    """

    metadata = build_keyword_coverage_metadata(
        industry=industry,
        profile=profile,
        keyword_hits=keyword_hits,
        keyword_total=keyword_total,
        has_job_description=has_job_description,
        source=source,
    )
    if metadata is None or db is None or not hasattr(db, "add"):
        return False
    effective_user_id = user_id if isinstance(user_id, str) and user_id else None
    try:
        added = db.add(
            UsageAnalytics(
                user_id=effective_user_id,
                device_fingerprint=None,
                action=ATS_KEYWORD_COVERAGE_ACTION,
                resource_type=ATS_KEYWORD_COVERAGE_RESOURCE_TYPE,
                event_metadata=metadata,
                ip_address=None,
                user_agent=None,
            )
        )
        if inspect.isawaitable(added):
            await added
        if commit:
            await db.commit()
    except Exception as exc:
        logger.warning(
            "ATS keyword coverage event persistence failed (%s)",
            type(exc).__name__,
        )
        if commit:
            try:
                await db.rollback()
            except Exception:
                pass
        return False
    return True


def parse_keyword_event_metadata(metadata: Any) -> Optional[tuple[int, int, int]]:
    """Return validated ``(hits, misses, total)`` counts or ``None``."""

    if not isinstance(metadata, Mapping):
        return None
    hits = _coerce_count(metadata.get("keyword_hits"))
    total = _coerce_count(metadata.get("keyword_total"))
    if hits is None or total is None or hits > total:
        return None
    raw_misses = metadata.get("keyword_misses")
    if raw_misses is None:
        return hits, total - hits, total
    misses = _coerce_count(raw_misses)
    if misses is None or hits + misses != total:
        return None
    return hits, misses, total


@dataclass
class _AnalysisGroup:
    analyses: int = 0
    scores: list[float] = field(default_factory=list)
    users: set[str] = field(default_factory=set)

    def add(self, *, score: float, user_id: str | None) -> None:
        self.analyses += 1
        self.scores.append(score)
        if user_id:
            self.users.add(user_id)


@dataclass
class _KeywordGroup:
    runs: int = 0
    hits: int = 0
    misses: int = 0
    total: int = 0
    jd_runs: int = 0
    users: set[str] = field(default_factory=set)
    sources: Counter[str] = field(default_factory=Counter)

    def add(
        self,
        *,
        user_id: str,
        hits: int,
        misses: int,
        total: int,
        has_job_description: bool,
        source: str,
    ) -> None:
        self.runs += 1
        self.hits += hits
        self.misses += misses
        self.total += total
        if has_job_description:
            self.jd_runs += 1
        self.users.add(user_id)
        self.sources[source] += 1


def _bucket_template() -> list[dict[str, Any]]:
    return [
        {
            "bucket": label,
            "lower_bound": lower,
            "upper_bound": 100.0 if label == BUCKETS[-1][2] else round(upper - 0.01, 2),
            "upper_inclusive": label == BUCKETS[-1][2],
            "count": 0,
            "pct": 0.0,
        }
        for lower, upper, label in BUCKETS
    ]


def _score_distribution(scores: list[float]) -> list[dict[str, Any]]:
    buckets = _bucket_template()
    for score in scores:
        label = BUCKETS[-1][2] if score >= 90 else BUCKETS[int(score // 10)][2]
        for bucket in buckets:
            if bucket["bucket"] == label:
                bucket["count"] += 1
                break
    for bucket in buckets:
        bucket["pct"] = _pct(bucket["count"], len(scores))
    return buckets


def _analysis_fields(group: _AnalysisGroup | None) -> dict[str, Any]:
    analyses = group.analyses if group else 0
    scores = group.scores if group else []
    users = group.users if group else set()
    return {
        "analyses": analyses,
        "distinct_users": len(users),
        "mean_score": _round(statistics.fmean(scores)) if scores else None,
        "median_score": _round(statistics.median(scores)) if scores else None,
        "score_distribution": _score_distribution(scores),
    }


def _keyword_fields(
    group: _KeywordGroup | None,
    *,
    visible: bool,
) -> dict[str, Any]:
    if not visible:
        return {
            "keyword_hits": None,
            "keyword_misses": None,
            "keyword_total": None,
            "keyword_hit_rate_pct": None,
            "keyword_sample_runs": None,
            "keyword_sample_users": None,
            "keyword_jd_runs": None,
        }
    if group is None or group.runs == 0:
        return {
            "keyword_hits": None,
            "keyword_misses": None,
            "keyword_total": None,
            "keyword_hit_rate_pct": None,
            "keyword_sample_runs": 0,
            "keyword_sample_users": 0,
            "keyword_jd_runs": 0,
        }
    return {
        "keyword_hits": group.hits,
        "keyword_misses": group.misses,
        "keyword_total": group.total,
        "keyword_hit_rate_pct": (
            round(group.hits / group.total * 100, 2) if group.total > 0 else None
        ),
        "keyword_sample_runs": group.runs,
        "keyword_sample_users": len(group.users),
        "keyword_jd_runs": group.jd_runs,
    }


def _suppressed_fields() -> dict[str, Any]:
    return {
        "analyses": None,
        "distinct_users": None,
        "mean_score": None,
        "median_score": None,
        "score_distribution": [],
        "keyword_hits": None,
        "keyword_misses": None,
        "keyword_total": None,
        "keyword_hit_rate_pct": None,
        "keyword_sample_runs": None,
        "keyword_sample_users": None,
        "keyword_jd_runs": None,
    }


def _row_status(
    *,
    analysis_group: _AnalysisGroup | None,
    keyword_group: _KeywordGroup | None,
) -> tuple[str, list[str]]:
    analyses = analysis_group.analyses if analysis_group else 0
    analysis_users = len(analysis_group.users) if analysis_group else 0
    runs = keyword_group.runs if keyword_group else 0
    keyword_users = len(keyword_group.users) if keyword_group else 0

    reasons: list[str] = []
    if analyses > 0 and analysis_users < MIN_GROUP_USERS:
        reasons.append("analyses_cohort_below_minimum")
    if runs > 0 and (keyword_users < MIN_GROUP_USERS or runs < MIN_KEYWORD_RUNS):
        reasons.append("keyword_cohort_below_minimum")
    if reasons:
        return "insufficient_sample", reasons
    if runs > 0:
        if keyword_group is not None and keyword_group.total > 0:
            return "measured", []
        return "not_instrumented", []
    if analyses > 0:
        return "not_instrumented", []
    return "no_analyses", []


def _build_row(
    *,
    dimension: str,
    key: str,
    label: str,
    supported: bool,
    keyword_instrumented: bool,
    analysis_group: _AnalysisGroup | None,
    keyword_group: _KeywordGroup | None,
) -> dict[str, Any]:
    status, reasons = _row_status(
        analysis_group=analysis_group,
        keyword_group=keyword_group,
    )
    suppressed = status == "insufficient_sample"
    if suppressed:
        metrics = _suppressed_fields()
    else:
        metrics = _analysis_fields(analysis_group)
        metrics.update(_keyword_fields(keyword_group, visible=True))
    return {
        dimension: key,
        "label": label,
        "supported": supported,
        "keyword_instrumented": keyword_instrumented,
        **metrics,
        "coverage_status": status,
        "suppressed": suppressed,
        "suppression_reasons": reasons,
    }


def _catalog() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for key, profile in INDUSTRY_PROFILES.items():
        keywords = profile.get("keywords") or {}
        rows.append(
            {
                "key": key,
                "label": profile.get("label", key),
                "keyword_count": len(keywords),
                "total_weight": round(sum(float(weight) for weight in keywords.values()), 2),
                "supported": True,
                "keyword_instrumented": bool(keywords),
            }
        )
    return rows


def _suppressed_totals(reasons: list[str]) -> dict[str, Any]:
    return {
        **_suppressed_fields(),
        "suppressed": True,
        "suppression_reasons": reasons,
    }


def _totals_fields(
    analysis_group: _AnalysisGroup,
    keyword_group: _KeywordGroup,
) -> dict[str, Any]:
    metrics = _analysis_fields(analysis_group)
    metrics.update(_keyword_fields(keyword_group if keyword_group.runs > 0 else None, visible=True))
    return {
        **metrics,
        "suppressed": False,
        "suppression_reasons": [],
    }


class AdminAtsCoverageService:
    async def coverage_report(
        self,
        db: AsyncSession,
        *,
        days: int = 30,
        start_date: date | str | None = None,
        end_date: date | str | None = None,
        industry: str | None = None,
        profile: str | None = None,
        plan: str | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        days = max(1, min(int(days), MAX_RANGE_DAYS))
        start_day, end_day, start_at, end_at = _resolve_range(
            days=days, start_date=start_date, end_date=end_date
        )
        selected_range_days = (end_day - start_day).days + 1
        industries = _filtered_industries(industry)
        profiles = _filtered_profiles(profile)
        plans = _filtered_plans(plan)

        score_expr = func.coalesce(Optimization.ats_score_after, Optimization.ats_score)
        opt_stmt = (
            select(
                score_expr.label("ats_score"),
                Optimization.industry,
                Optimization.profile,
                Optimization.created_at,
                Optimization.user_id,
                User.subscription_plan,
            )
            .outerjoin(User, User.id == Optimization.user_id)
            .where(
                Optimization.created_at >= start_at,
                Optimization.created_at < end_at,
                Optimization.is_auto_save.is_(False),
                Optimization.is_checkpoint.is_(False),
            )
        )
        internal_user_filter = exclude_internal_user(
            Optimization.user_id, include_internal=include_internal
        )
        if internal_user_filter is not None:
            opt_stmt = opt_stmt.where(internal_user_filter)
        opt_rows = (await db.execute(opt_stmt)).all()

        total_analysis = _AnalysisGroup()
        by_industry_analysis: dict[str, _AnalysisGroup] = defaultdict(_AnalysisGroup)
        by_profile_analysis: dict[str, _AnalysisGroup] = defaultdict(_AnalysisGroup)

        rows_scanned = 0
        excluded_filtered = 0
        excluded_invalid = 0
        included_analyses = 0
        unknown_industry_analyses = 0

        for row in opt_rows:
            rows_scanned += 1
            industry_key = normalize_industry(row.industry) or UNKNOWN
            profile_key = normalize_profile(row.profile) or UNKNOWN
            plan_key = normalize_plan(row.subscription_plan)

            if industries and industry_key not in industries:
                excluded_filtered += 1
                continue
            if profiles and profile_key not in profiles:
                excluded_filtered += 1
                continue
            if plans and plan_key not in plans:
                excluded_filtered += 1
                continue

            score = normalize_score(row.ats_score)
            if score is None:
                excluded_invalid += 1
                continue

            user_id = str(row.user_id) if row.user_id else None
            included_analyses += 1
            if industry_key == UNKNOWN:
                unknown_industry_analyses += 1
            total_analysis.add(score=score, user_id=user_id)
            by_industry_analysis[industry_key].add(score=score, user_id=user_id)
            by_profile_analysis[profile_key].add(score=score, user_id=user_id)

        event_stmt = (
            select(
                UsageAnalytics.user_id,
                UsageAnalytics.event_metadata,
                UsageAnalytics.created_at,
                User.subscription_plan,
            )
            .outerjoin(User, User.id == UsageAnalytics.user_id)
            .where(
                UsageAnalytics.action == ATS_KEYWORD_COVERAGE_ACTION,
                UsageAnalytics.created_at >= start_at,
                UsageAnalytics.created_at < end_at,
            )
            .order_by(UsageAnalytics.created_at, UsageAnalytics.id)
            .limit(MAX_EVENT_ROWS + 1)
        )
        internal_event_filter = exclude_internal_event(include_internal=include_internal)
        if internal_event_filter is not None:
            event_stmt = event_stmt.where(internal_event_filter)
        event_rows = (await db.execute(event_stmt)).all()

        truncated_events = len(event_rows) > MAX_EVENT_ROWS
        if truncated_events:
            event_rows = event_rows[:MAX_EVENT_ROWS]

        total_keyword = _KeywordGroup()
        by_industry_keyword: dict[str, _KeywordGroup] = defaultdict(_KeywordGroup)
        by_profile_keyword: dict[str, _KeywordGroup] = defaultdict(_KeywordGroup)

        keyword_events_scanned = len(event_rows)
        keyword_events_included = 0
        keyword_events_unlinked = 0
        keyword_events_invalid = 0
        keyword_events_filtered = 0
        unknown_industry_keyword_events = 0

        for event_user_id, metadata, _created_at, subscription_plan in event_rows:
            if not event_user_id:
                keyword_events_unlinked += 1
                continue
            if not isinstance(metadata, Mapping):
                keyword_events_invalid += 1
                continue
            counts = parse_keyword_event_metadata(metadata)
            if counts is None:
                keyword_events_invalid += 1
                continue
            hits, misses, total = counts
            industry_key = normalize_industry(metadata.get("industry")) or UNKNOWN
            profile_key = normalize_profile(metadata.get("profile")) or UNKNOWN
            plan_key = normalize_plan(subscription_plan)

            if industries and industry_key not in industries:
                keyword_events_filtered += 1
                continue
            if profiles and profile_key not in profiles:
                keyword_events_filtered += 1
                continue
            if plans and plan_key not in plans:
                keyword_events_filtered += 1
                continue

            user_id = str(event_user_id)
            raw_source = metadata.get("source")
            source = (
                raw_source
                if isinstance(raw_source, str) and raw_source in KEYWORD_COVERAGE_SOURCES
                else "unknown"
            )
            has_jd = metadata.get("has_job_description") is True
            keyword_events_included += 1
            if industry_key == UNKNOWN:
                unknown_industry_keyword_events += 1
            total_keyword.add(
                user_id=user_id,
                hits=hits,
                misses=misses,
                total=total,
                has_job_description=has_jd,
                source=source,
            )
            by_industry_keyword[industry_key].add(
                user_id=user_id,
                hits=hits,
                misses=misses,
                total=total,
                has_job_description=has_jd,
                source=source,
            )
            by_profile_keyword[profile_key].add(
                user_id=user_id,
                hits=hits,
                misses=misses,
                total=total,
                has_job_description=has_jd,
                source=source,
            )

        catalog = _catalog()
        catalog_labels = {item["key"]: item["label"] for item in catalog}
        catalog_instrumented = {item["key"]: item["keyword_instrumented"] for item in catalog}

        industry_keys = list(INDUSTRY_PROFILES.keys())
        if (
            UNKNOWN in by_industry_analysis
            or UNKNOWN in by_industry_keyword
            or unknown_industry_analyses
            or unknown_industry_keyword_events
        ):
            industry_keys.append(UNKNOWN)
        profile_keys = sorted(set(by_profile_analysis) | set(by_profile_keyword))

        by_industry = [
            _build_row(
                dimension="industry",
                key=key,
                label=catalog_labels.get(key, UNKNOWN_LABEL),
                supported=key in INDUSTRY_PROFILES,
                keyword_instrumented=catalog_instrumented.get(key, False),
                analysis_group=by_industry_analysis.get(key),
                keyword_group=by_industry_keyword.get(key),
            )
            for key in industry_keys
        ]
        by_profile = [
            _build_row(
                dimension="profile",
                key=key,
                label=(
                    PERSONAS[key]["label"]
                    if key in VALID_PERSONA_KEYS and key in PERSONAS
                    else UNKNOWN_LABEL
                ),
                supported=key in VALID_PERSONA_KEYS,
                keyword_instrumented=key in VALID_PERSONA_KEYS,
                analysis_group=by_profile_analysis.get(key),
                keyword_group=by_profile_keyword.get(key),
            )
            for key in profile_keys
        ]

        suppressed_industry_rows = sum(1 for row in by_industry if row["suppressed"])
        initial_profile_suppressed = sum(1 for row in by_profile if row["suppressed"])
        complementary_suppression = (
            suppressed_industry_rows + initial_profile_suppressed
        ) > 0
        if complementary_suppression:
            # Industry and profile rows overlap. Withholding totals alone would
            # still allow a hidden profile/industry cohort to be recovered by
            # subtracting visible rows across dimensions, so the secondary
            # profile breakdown is withheld entirely whenever any cohort is
            # suppressed. Visible industry rows stay disjoint and publishable.
            for row in by_profile:
                reasons = list(row["suppression_reasons"])
                if "complementary_suppression" not in reasons:
                    reasons.append("complementary_suppression")
                row.update(_suppressed_fields())
                row["suppressed"] = True
                row["suppression_reasons"] = reasons
        suppressed_profile_rows = sum(1 for row in by_profile if row["suppressed"])

        total_analysis_users = len(total_analysis.users)
        total_keyword_users = len(total_keyword.users)
        filtered_suppressed = (
            total_analysis.analyses > 0 and total_analysis_users < MIN_GROUP_USERS
        ) or (
            total_keyword.runs > 0
            and (total_keyword_users < MIN_GROUP_USERS or total_keyword.runs < MIN_KEYWORD_RUNS)
        )
        suppression_reasons: list[str] = []
        if filtered_suppressed:
            suppression_reasons.append("filtered_cohort_below_minimum")
        if complementary_suppression:
            suppression_reasons.append("complementary_suppression")

        if filtered_suppressed or complementary_suppression:
            totals = _suppressed_totals(suppression_reasons)
        else:
            totals = _totals_fields(total_analysis, total_keyword)

        rows_reconciled = (
            rows_scanned == included_analyses + excluded_invalid + excluded_filtered
        )
        keyword_reconciled = (
            keyword_events_scanned
            == keyword_events_included
            + keyword_events_unlinked
            + keyword_events_invalid
            + keyword_events_filtered
        )

        return {
            "days": selected_range_days,
            "start_date": start_day.isoformat(),
            "end_date": end_day.isoformat(),
            "timezone": "UTC",
            "date_range": {
                "start": start_at.isoformat(),
                "end": end_at.isoformat(),
                "days": selected_range_days,
                "timezone": "UTC",
            },
            "filters": {
                "days": selected_range_days,
                "start_date": start_day.isoformat(),
                "end_date": end_day.isoformat(),
                "industry": industries or None,
                "profile": profiles or None,
                "plan": plans or None,
                "timezone": "UTC",
            },
            "cohort": await cohort_context(db, include_internal=include_internal),
            "minimum_users": MIN_GROUP_USERS,
            "minimum_keyword_runs": MIN_KEYWORD_RUNS,
            "suppressed": bool(totals["suppressed"]),
            "suppression": {
                "minimum_users": MIN_GROUP_USERS,
                "minimum_keyword_runs": MIN_KEYWORD_RUNS,
                "rule": (
                    "Hide numeric metrics for rows with fewer than 5 distinct users or fewer "
                    "than 5 keyword sample runs; withhold totals when any breakdown cohort is "
                    "suppressed or the filtered selection has fewer than 5 distinct users."
                ),
                "filtered_suppressed": filtered_suppressed,
                "complementary_suppression": complementary_suppression,
                "suppressed_industry_rows": suppressed_industry_rows,
                "suppressed_profile_rows": suppressed_profile_rows,
            },
            "catalog": catalog,
            "totals": totals,
            "by_industry": by_industry,
            "by_profile": by_profile,
            "excluded": {
                "invalid_scores": excluded_invalid,
                "auto_save_rows_excluded": True,
                "unlinked_keyword_events": keyword_events_unlinked,
            },
            "reconciliation": {
                "source": "optimizations+usage_analytics",
                "rows_scanned": rows_scanned,
                "included": included_analyses,
                "excluded_invalid": excluded_invalid,
                "excluded_filtered": excluded_filtered,
                "unknown_industry": unknown_industry_analyses,
                "unknown_industry_keyword_events": unknown_industry_keyword_events,
                "keyword_events": keyword_events_included,
                "keyword_events_scanned": keyword_events_scanned,
                "keyword_events_unlinked": keyword_events_unlinked,
                "keyword_events_invalid": keyword_events_invalid,
                "keyword_events_filtered": keyword_events_filtered,
                "keyword_events_truncated": truncated_events,
                "reconciled": rows_reconciled and keyword_reconciled and not truncated_events,
            },
            "privacy": {
                "aggregate_only": True,
                "per_user_rows": False,
                "content_fields_read": [
                    "optimizations.ats_score_after",
                    "optimizations.ats_score",
                    "optimizations.industry",
                    "optimizations.profile",
                    "optimizations.created_at",
                    "optimizations.user_id",
                    "users.subscription_plan",
                    "usage_analytics.action",
                    "usage_analytics.event_metadata (count-only keyword coverage fields)",
                    "usage_analytics.created_at",
                    "usage_analytics.user_id",
                ],
                "content_fields_excluded": [
                    "resume and LaTeX content",
                    "job descriptions",
                    "job description keywords",
                    "prompts and model output",
                    "optimization change payloads",
                    "user identities and emails",
                    "per-user rows",
                ],
                "stored_keyword_event_fields": [
                    "industry",
                    "profile",
                    "keyword_hits",
                    "keyword_total",
                    "keyword_misses",
                    "has_job_description",
                    "source",
                ],
            },
            "notes": [
                "Keyword coverage counts are computed from count-only ats_keyword_coverage events; job description text and keyword names are never stored or returned.",
                "Rows with no keyword events are marked not_instrumented rather than shown as a zero hit rate.",
                "Unrecognized or missing industry/profile values are mapped to the unknown bucket; arbitrary stored strings are never echoed.",
                "Auto-save checkpoints are not optimization analyses and are excluded.",
                "Groups with fewer than 5 distinct users or fewer than 5 keyword sample runs withhold numeric metrics; totals are withheld when any breakdown cohort is suppressed.",
                "Catalog profiles with no analyses in the selected period are shown with coverage_status no_analyses.",
            ],
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }


admin_ats_coverage_service = AdminAtsCoverageService()
