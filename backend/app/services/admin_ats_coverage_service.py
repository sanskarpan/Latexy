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
import uuid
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
    _filtered_plans,
    _filtered_profiles,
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


def count_latex_profile_keyword_hits(
    latex_content: str | None,
    industry_key: str | None,
) -> tuple[int, int]:
    """Extract plain text from raw LaTeX and count profile keyword hits.

    Optimization and standalone ATS-score sources share this helper so both
    instrument the same extracted text with the same matcher.
    """

    key = normalize_industry(industry_key)
    total = len(INDUSTRY_PROFILES.get(key, {}).get("keywords") or {}) if key else 0
    if total == 0 or not isinstance(latex_content, str) or not latex_content.strip():
        return 0, total
    try:
        from .ats_scoring_service import ats_scoring_service

        text = ats_scoring_service._extract_text_from_latex(latex_content)
    except Exception:
        text = latex_content
    return count_profile_keyword_hits(text, key)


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


def _keyword_event_id(idempotency_key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"latexy:ats-keyword-coverage:{idempotency_key}"))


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
    idempotency_key: str | None = None,
) -> bool:
    """Persist one count-only keyword coverage event; analytics never blocks work.

    Callers on a transaction path (``record_optimization``) pass
    ``commit=False`` so the event shares the existing commit. No raw document
    text, keyword names, IP address or user agent is accepted or stored.

    ``idempotency_key`` derives a deterministic primary key so worker retries
    of the same job update nothing and never duplicate a coverage event. The
    opaque key itself is not stored in event metadata.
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
    event_id = _keyword_event_id(idempotency_key) if idempotency_key else None
    effective_user_id = user_id if isinstance(user_id, str) and user_id else None
    try:
        if event_id and hasattr(db, "execute"):
            try:
                existing = await db.execute(
                    select(UsageAnalytics.id).where(UsageAnalytics.id == event_id)
                )
                if existing.scalar_one_or_none() is not None:
                    return False
            except Exception:
                pass
        record_kwargs: dict[str, Any] = {
            "user_id": effective_user_id,
            "device_fingerprint": None,
            "action": ATS_KEYWORD_COVERAGE_ACTION,
            "resource_type": ATS_KEYWORD_COVERAGE_RESOURCE_TYPE,
            "event_metadata": metadata,
            "ip_address": None,
            "user_agent": None,
        }
        if event_id:
            record_kwargs["id"] = event_id
        added = db.add(UsageAnalytics(**record_kwargs))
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


async def record_ats_score_keyword_coverage(
    *,
    latex_content: str | None,
    job_id: str | None,
    user_id: str | None,
    industry_key: Any,
    profile: Any = None,
    has_job_description: bool = False,
    session_factory: Any = None,
) -> bool:
    """Record one standalone ATS-score keyword coverage event.

    Synchronous worker tasks call this through ``asyncio.run`` with a
    disposable engine so event-loop-bound connections never leak across
    Celery retries. ``session_factory`` is injectable for tests.
    """

    if not isinstance(user_id, str) or not user_id:
        return False
    engine = None
    if session_factory is None:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        from ..core.config import settings
        from ..utils.db_url import normalize_database_url

        raw_url = getattr(settings, "DATABASE_URL", "") or ""
        if not raw_url:
            logger.warning("DATABASE_URL not set — cannot record ATS keyword coverage")
            return False
        engine = create_async_engine(normalize_database_url(raw_url), poolclass=NullPool)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        keyword_hits, keyword_total = count_latex_profile_keyword_hits(latex_content, industry_key)
        async with session_factory() as db:
            return await record_keyword_coverage_event(
                db,
                user_id=user_id,
                industry=industry_key,
                profile=profile,
                keyword_hits=keyword_hits,
                keyword_total=keyword_total,
                has_job_description=has_job_description,
                source="ats_score",
                commit=True,
                idempotency_key=f"ats_score:{job_id}" if job_id else None,
            )
    except Exception as exc:
        logger.warning(
            "ATS keyword coverage event persistence failed (%s)",
            type(exc).__name__,
        )
        return False
    finally:
        if engine is not None:
            await engine.dispose()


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


def _cohort_below_minimum(
    analysis_group: _AnalysisGroup | None,
    keyword_group: _KeywordGroup | None,
) -> bool:
    analyses = analysis_group.analyses if analysis_group else 0
    analysis_users = len(analysis_group.users) if analysis_group else 0
    runs = keyword_group.runs if keyword_group else 0
    keyword_users = len(keyword_group.users) if keyword_group else 0
    return (analyses > 0 and analysis_users < MIN_GROUP_USERS) or (
        runs > 0 and (keyword_users < MIN_GROUP_USERS or runs < MIN_KEYWORD_RUNS)
    )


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
        # Excluded complements for profile/plan filters, grouped by the cells
        # that can be published. A small complement within a cell would let an
        # unfiltered report minus a filtered report isolate that small cohort.
        profile_comp_analysis_total = _AnalysisGroup()
        profile_comp_analysis_industry: dict[str, _AnalysisGroup] = defaultdict(_AnalysisGroup)
        plan_comp_analysis_total = _AnalysisGroup()
        plan_comp_analysis_industry: dict[str, _AnalysisGroup] = defaultdict(_AnalysisGroup)
        plan_comp_analysis_profile: dict[str, _AnalysisGroup] = defaultdict(_AnalysisGroup)
        joint_comp_analysis_total = _AnalysisGroup()
        joint_comp_analysis_industry: dict[str, _AnalysisGroup] = defaultdict(_AnalysisGroup)
        industry_comp_analysis_total = _AnalysisGroup()
        industry_comp_analysis_profile: dict[str, _AnalysisGroup] = defaultdict(_AnalysisGroup)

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
            passes_industry = not industries or industry_key in industries
            passes_profile = not profiles or profile_key in profiles
            passes_plan = not plans or plan_key in plans
            user_id = str(row.user_id) if row.user_id else None

            if not (passes_industry and passes_profile and passes_plan):
                excluded_filtered += 1
                if passes_industry and passes_plan and not passes_profile and profiles:
                    score = normalize_score(row.ats_score)
                    if score is not None:
                        profile_comp_analysis_total.add(score=score, user_id=user_id)
                        profile_comp_analysis_industry[industry_key].add(
                            score=score, user_id=user_id
                        )
                if passes_industry and passes_profile and not passes_plan and plans:
                    score = normalize_score(row.ats_score)
                    if score is not None:
                        plan_comp_analysis_total.add(score=score, user_id=user_id)
                        plan_comp_analysis_industry[industry_key].add(
                            score=score, user_id=user_id
                        )
                        plan_comp_analysis_profile[profile_key].add(
                            score=score, user_id=user_id
                        )
                if (
                    profiles
                    and plans
                    and passes_industry
                    and not passes_profile
                    and not passes_plan
                ):
                    score = normalize_score(row.ats_score)
                    if score is not None:
                        joint_comp_analysis_total.add(score=score, user_id=user_id)
                        joint_comp_analysis_industry[industry_key].add(
                            score=score, user_id=user_id
                        )
                if (
                    industries
                    and passes_profile
                    and passes_plan
                    and not passes_industry
                ):
                    score = normalize_score(row.ats_score)
                    if score is not None:
                        industry_comp_analysis_total.add(score=score, user_id=user_id)
                        industry_comp_analysis_profile[profile_key].add(
                            score=score, user_id=user_id
                        )
                continue

            score = normalize_score(row.ats_score)
            if score is None:
                excluded_invalid += 1
                continue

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
            .order_by(UsageAnalytics.created_at.desc(), UsageAnalytics.id.desc())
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
        profile_comp_keyword_total = _KeywordGroup()
        profile_comp_keyword_industry: dict[str, _KeywordGroup] = defaultdict(_KeywordGroup)
        plan_comp_keyword_total = _KeywordGroup()
        plan_comp_keyword_industry: dict[str, _KeywordGroup] = defaultdict(_KeywordGroup)
        plan_comp_keyword_profile: dict[str, _KeywordGroup] = defaultdict(_KeywordGroup)
        joint_comp_keyword_total = _KeywordGroup()
        joint_comp_keyword_industry: dict[str, _KeywordGroup] = defaultdict(_KeywordGroup)
        industry_comp_keyword_total = _KeywordGroup()
        industry_comp_keyword_profile: dict[str, _KeywordGroup] = defaultdict(_KeywordGroup)

        keyword_events_scanned = len(event_rows)
        keyword_events_included = 0
        keyword_events_unlinked = 0
        keyword_events_invalid = 0
        keyword_events_filtered = 0
        unknown_industry_keyword_events = 0

        def _add_keyword(
            group: _KeywordGroup,
            *,
            user_id: str,
            hits: int,
            misses: int,
            total: int,
            has_jd: bool,
            source: str,
        ) -> None:
            group.add(
                user_id=user_id,
                hits=hits,
                misses=misses,
                total=total,
                has_job_description=has_jd,
                source=source,
            )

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
            passes_industry = not industries or industry_key in industries
            passes_profile = not profiles or profile_key in profiles
            passes_plan = not plans or plan_key in plans
            user_id = str(event_user_id)
            raw_source = metadata.get("source")
            source = (
                raw_source
                if isinstance(raw_source, str) and raw_source in KEYWORD_COVERAGE_SOURCES
                else "unknown"
            )
            has_jd = metadata.get("has_job_description") is True

            if not (passes_industry and passes_profile and passes_plan):
                keyword_events_filtered += 1
                if passes_industry and passes_plan and not passes_profile and profiles:
                    _add_keyword(
                        profile_comp_keyword_total,
                        user_id=user_id,
                        hits=hits,
                        misses=misses,
                        total=total,
                        has_jd=has_jd,
                        source=source,
                    )
                    _add_keyword(
                        profile_comp_keyword_industry[industry_key],
                        user_id=user_id,
                        hits=hits,
                        misses=misses,
                        total=total,
                        has_jd=has_jd,
                        source=source,
                    )
                if passes_industry and passes_profile and not passes_plan and plans:
                    _add_keyword(
                        plan_comp_keyword_total,
                        user_id=user_id,
                        hits=hits,
                        misses=misses,
                        total=total,
                        has_jd=has_jd,
                        source=source,
                    )
                    _add_keyword(
                        plan_comp_keyword_industry[industry_key],
                        user_id=user_id,
                        hits=hits,
                        misses=misses,
                        total=total,
                        has_jd=has_jd,
                        source=source,
                    )
                    _add_keyword(
                        plan_comp_keyword_profile[profile_key],
                        user_id=user_id,
                        hits=hits,
                        misses=misses,
                        total=total,
                        has_jd=has_jd,
                        source=source,
                    )
                if (
                    profiles
                    and plans
                    and passes_industry
                    and not passes_profile
                    and not passes_plan
                ):
                    _add_keyword(
                        joint_comp_keyword_total,
                        user_id=user_id,
                        hits=hits,
                        misses=misses,
                        total=total,
                        has_jd=has_jd,
                        source=source,
                    )
                    _add_keyword(
                        joint_comp_keyword_industry[industry_key],
                        user_id=user_id,
                        hits=hits,
                        misses=misses,
                        total=total,
                        has_jd=has_jd,
                        source=source,
                    )
                if (
                    industries
                    and passes_profile
                    and passes_plan
                    and not passes_industry
                ):
                    _add_keyword(
                        industry_comp_keyword_total,
                        user_id=user_id,
                        hits=hits,
                        misses=misses,
                        total=total,
                        has_jd=has_jd,
                        source=source,
                    )
                    _add_keyword(
                        industry_comp_keyword_profile[profile_key],
                        user_id=user_id,
                        hits=hits,
                        misses=misses,
                        total=total,
                        has_jd=has_jd,
                        source=source,
                    )
                continue

            keyword_events_included += 1
            if industry_key == UNKNOWN:
                unknown_industry_keyword_events += 1
            for group in (
                total_keyword,
                by_industry_keyword[industry_key],
                by_profile_keyword[profile_key],
            ):
                _add_keyword(
                    group,
                    user_id=user_id,
                    hits=hits,
                    misses=misses,
                    total=total,
                    has_jd=has_jd,
                    source=source,
                )

        catalog = _catalog()
        catalog_labels = {item["key"]: item["label"] for item in catalog}
        catalog_instrumented = {item["key"]: item["keyword_instrumented"] for item in catalog}

        has_unknown_industry = (
            UNKNOWN in by_industry_analysis
            or UNKNOWN in by_industry_keyword
            or unknown_industry_analyses > 0
            or unknown_industry_keyword_events > 0
        )
        if industries:
            industry_keys = [key for key in INDUSTRY_PROFILES if key in industries]
            if UNKNOWN in industries:
                industry_keys.append(UNKNOWN)
        else:
            industry_keys = list(INDUSTRY_PROFILES.keys())
            if has_unknown_industry:
                industry_keys.append(UNKNOWN)

        present_profile_keys = set(by_profile_analysis) | set(by_profile_keyword)
        if profiles:
            profile_keys = sorted(
                key
                for key in profiles
                if key in VALID_PERSONA_KEYS or key == UNKNOWN or key in present_profile_keys
            )
        else:
            profile_keys = sorted(present_profile_keys)

        if profiles:
            total_profile_complement_leak = _cohort_below_minimum(
                profile_comp_analysis_total, profile_comp_keyword_total
            )
            profile_complement_industry_keys = {
                key
                for key in industry_keys
                if _cohort_below_minimum(
                    profile_comp_analysis_industry.get(key),
                    profile_comp_keyword_industry.get(key),
                )
            }
        else:
            total_profile_complement_leak = False
            profile_complement_industry_keys = set()

        if plans:
            total_plan_complement_leak = _cohort_below_minimum(
                plan_comp_analysis_total, plan_comp_keyword_total
            )
            plan_complement_industry_keys = {
                key
                for key in industry_keys
                if _cohort_below_minimum(
                    plan_comp_analysis_industry.get(key),
                    plan_comp_keyword_industry.get(key),
                )
            }
            plan_complement_profile_keys = {
                key
                for key in profile_keys
                if _cohort_below_minimum(
                    plan_comp_analysis_profile.get(key),
                    plan_comp_keyword_profile.get(key),
                )
            }
        else:
            total_plan_complement_leak = False
            plan_complement_industry_keys = set()
            plan_complement_profile_keys = set()

        if profiles and plans:
            total_joint_complement_leak = _cohort_below_minimum(
                joint_comp_analysis_total, joint_comp_keyword_total
            )
            joint_complement_industry_keys = {
                key
                for key in industry_keys
                if _cohort_below_minimum(
                    joint_comp_analysis_industry.get(key),
                    joint_comp_keyword_industry.get(key),
                )
            }
        else:
            total_joint_complement_leak = False
            joint_complement_industry_keys = set()

        if industries:
            total_industry_complement_leak = _cohort_below_minimum(
                industry_comp_analysis_total, industry_comp_keyword_total
            )
            industry_complement_profile_keys = {
                key
                for key in profile_keys
                if _cohort_below_minimum(
                    industry_comp_analysis_profile.get(key),
                    industry_comp_keyword_profile.get(key),
                )
            }
        else:
            total_industry_complement_leak = False
            industry_complement_profile_keys = set()
        industry_complement_suppression = (
            total_industry_complement_leak or bool(industry_complement_profile_keys)
        )

        profile_complement_suppression = total_profile_complement_leak or bool(
            profile_complement_industry_keys
        )
        plan_complement_suppression = total_plan_complement_leak or bool(
            plan_complement_industry_keys or plan_complement_profile_keys
        )
        joint_complement_suppression = total_joint_complement_leak or bool(
            joint_complement_industry_keys
        )
        filter_complement_suppression = (
            profile_complement_suppression
            or plan_complement_suppression
            or joint_complement_suppression
            or industry_complement_suppression
        )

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

        complement_industry_keys = (
            profile_complement_industry_keys
            | plan_complement_industry_keys
            | joint_complement_industry_keys
        )

        def _suppress_by_complement(row: dict[str, Any]) -> None:
            reasons = list(row["suppression_reasons"])
            if "complement_cohort_below_minimum" not in reasons:
                reasons.append("complement_cohort_below_minimum")
            row.update(_suppressed_fields())
            row["suppressed"] = True
            row["coverage_status"] = "insufficient_sample"
            row["suppression_reasons"] = reasons

        for row in by_industry:
            if row["industry"] in complement_industry_keys:
                _suppress_by_complement(row)
        for row in by_profile:
            if industry_complement_suppression or row["profile"] in plan_complement_profile_keys:
                _suppress_by_complement(row)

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
        if filter_complement_suppression:
            suppression_reasons.append("complement_cohort_below_minimum")

        report_suppressed = (
            filtered_suppressed or complementary_suppression or filter_complement_suppression
        )
        if report_suppressed:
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
        reconciled = rows_reconciled and keyword_reconciled and not truncated_events

        def _visible_count(value: int) -> Optional[int]:
            return None if report_suppressed else value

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
            "suppressed": report_suppressed,
            "suppression": {
                "minimum_users": MIN_GROUP_USERS,
                "minimum_keyword_runs": MIN_KEYWORD_RUNS,
                "rule": (
                    "Hide numeric metrics for rows with fewer than 5 distinct users or fewer "
                    "than 5 keyword sample runs; withhold totals when any breakdown cohort is "
                    "suppressed, the filtered selection has fewer than 5 distinct users, or a "
                    "industry/profile/plan filter's excluded complement within a cell has fewer "
                    "than 5 distinct users. Comparative differencing across different date windows "
                    "or between overlapping multi-value filter sets (for example plan=pro,basic "
                    "minus plan=pro) is an accepted residual risk."
                ),
                "filtered_suppressed": filtered_suppressed,
                "complementary_suppression": complementary_suppression,
                "filter_complement_suppression": filter_complement_suppression,
                "profile_complement_suppression": profile_complement_suppression,
                "plan_complement_suppression": plan_complement_suppression,
                "joint_complement_suppression": joint_complement_suppression,
                "industry_complement_suppression": industry_complement_suppression,
                "suppressed_industry_rows": suppressed_industry_rows,
                "suppressed_profile_rows": suppressed_profile_rows,
            },
            "catalog": catalog,
            "totals": totals,
            "by_industry": by_industry,
            "by_profile": by_profile,
            "excluded": {
                "invalid_scores": _visible_count(excluded_invalid),
                "auto_save_rows_excluded": True,
                "unlinked_keyword_events": _visible_count(keyword_events_unlinked),
                "suppressed": report_suppressed,
            },
            "reconciliation": {
                "source": "optimizations+usage_analytics",
                "rows_scanned": _visible_count(rows_scanned),
                "included": _visible_count(included_analyses),
                "excluded_invalid": _visible_count(excluded_invalid),
                "excluded_filtered": _visible_count(excluded_filtered),
                "unknown_industry": _visible_count(unknown_industry_analyses),
                "unknown_industry_keyword_events": _visible_count(
                    unknown_industry_keyword_events
                ),
                "keyword_events": _visible_count(keyword_events_included),
                "keyword_events_scanned": _visible_count(keyword_events_scanned),
                "keyword_events_unlinked": _visible_count(keyword_events_unlinked),
                "keyword_events_invalid": _visible_count(keyword_events_invalid),
                "keyword_events_filtered": _visible_count(keyword_events_filtered),
                "keyword_events_truncated": truncated_events,
                "reconciled": reconciled,
                "suppressed": report_suppressed,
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
                "accepted_residual_risks": [
                    "period-window comparative differencing (subtracting one date window's aggregate from another) is accepted residual risk",
                    "comparative differencing between overlapping multi-value filter sets is an accepted residual risk"
                ],
            },
            "notes": [
                "Keyword coverage counts are computed from count-only ats_keyword_coverage events; job description text and keyword names are never stored or returned.",
                "Rows with no keyword events are marked not_instrumented rather than shown as a zero hit rate.",
                "Unrecognized or missing industry/profile values are mapped to the unknown bucket; arbitrary stored strings are never echoed.",
                "Auto-save checkpoints are not optimization analyses and are excluded.",
                "Groups with fewer than 5 distinct users or fewer than 5 keyword sample runs withhold numeric metrics; totals and reconciliation counts are withheld when any breakdown cohort is suppressed.",
                "Profile and plan filters also suppress a cell or total when its excluded complement (or the jointly excluded complement when both filters are active) has fewer than 5 distinct users, preventing unfiltered-minus-filtered differencing.",
                "Comparative differencing across different date windows is an accepted residual risk; each report only suppresses filters within its selected window.",
                "Standalone ATS scoring contributes keyword coverage events (source=ats_score) but not optimization analyses; analyses counts completed optimization rows only.",
                "Catalog profiles with no analyses in the selected period are shown with coverage_status no_analyses unless an industry filter narrows the report to the selected industries.",
                "If more than 200,000 keyword events match the period, only the most recent events are counted and reconciliation is marked false.",
            ],
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }


admin_ats_coverage_service = AdminAtsCoverageService()
