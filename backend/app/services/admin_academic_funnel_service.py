"""Admin academic CV and publication adoption funnel.

The report joins existing aggregate sources only:

* ``resumes`` / ``resume_templates`` for academic CV creates
  (``document_type = 'academic_cv'``) and their template category;
* first-party ``usage_analytics`` events for detection hits, conversions,
  ORCID fetch outcomes and publication inserts;
* ``optimizations`` and ``compilations`` for post-conversion outcomes.

No ORCID iD, publication title/author/venue/DOI/URL, résumé title or content,
role description, IP address or user identifier leaves this module. Small
template/category cohorts are suppressed, with complementary suppression of the
smallest visible row whenever another row in the same dimension is withheld.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import PLAN_FAMILY_ALIASES
from ..database import models
from .academic_funnel_events import (
    ACADEMIC_CV_CONVERTED_ACTION,
    ACADEMIC_CV_DETECTED_ACTION,
    ACADEMIC_FUNNEL_ACTIONS,
    ORCID_IMPORT_FAILED_ACTION,
    ORCID_IMPORT_SUCCEEDED_ACTION,
    PUBLICATION_INSERTED_ACTION,
)
from .analytics_definitions import (
    cohort_context,
    exclude_internal_event,
    exclude_internal_user,
)

UsageAnalytics = models.UsageAnalytics
User = models.User
Resume = models.Resume
ResumeTemplate = models.ResumeTemplate
Optimization = models.Optimization
Compilation = models.Compilation

MIN_SEGMENT_SIZE = 5
MAX_RANGE_DAYS = 365
MAX_PLAN_FILTERS = 25
MAX_COHORT_FILTERS = 36
SUBSCRIPTION_STATUSES = ("active", "trialing", "past_due", "cancel_scheduled")
DIMENSIONS = ("template_category", "template")
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

TEMPLATE_CATEGORY_LABELS: dict[str, str] = {
    "academic": "Academic / Research",
    "software_engineering": "Software Engineering",
    "finance": "Finance",
    "creative": "Creative & Design",
    "minimal": "Minimal / Clean",
    "ats_safe": "ATS-Safe",
    "two_column": "Two-Column",
    "executive": "Executive",
    "marketing": "Marketing & Sales",
    "medical": "Medical / Healthcare",
    "legal": "Legal",
    "graduate": "Graduate / Entry-Level",
    "regional": "Regional Formats",
    "presentation": "Presentations",
    "custom": "Manual / No template",
    "other": "Other template category",
    "unknown": "Unknown",
}
KNOWN_TEMPLATE_CATEGORIES = frozenset(
    key for key in TEMPLATE_CATEGORY_LABELS if key not in {"custom", "other", "unknown"}
)

_PLAN_LABELS = {
    "free": "Free",
    "basic": "Basic",
    "pro": "Pro",
    "byok": "BYOK",
    "team": "Team",
}


def _plan_bucket(value: str | None) -> str:
    normalized = (value or "free").strip().lower()
    if not normalized:
        return "free"
    return PLAN_FAMILY_ALIASES.get(normalized, normalized)


def _plan_label(key: str) -> str:
    return _PLAN_LABELS.get(key, key.replace("_", " ").title())


def _month_label(value: datetime | date) -> str:
    return f"{value.year:04d}-{value.month:02d}"


def _month_bounds(month: str) -> tuple[datetime, datetime]:
    if not isinstance(month, str) or _MONTH_RE.fullmatch(month) is None:
        raise ValueError("cohort must use the YYYY-MM format")
    year = int(month[:4])
    month_number = int(month[5:])
    start = datetime(year, month_number, 1, tzinfo=timezone.utc)
    if month_number == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(year, month_number + 1, 1, tzinfo=timezone.utc)
    return start, end


def _split_csv(value: str | None) -> list[str]:
    if value is None:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _as_date(value: date | str | None) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError("date range must use YYYY-MM-DD") from exc


def _resolve_range(
    *,
    days: int,
    start_date: date | str | None,
    end_date: date | str | None,
) -> tuple[date, date, datetime, datetime]:
    today = datetime.now(timezone.utc).date()
    start_day = _as_date(start_date)
    end_day = _as_date(end_date)
    if start_day is None and end_day is None:
        end_day = today
        start_day = end_day - timedelta(days=max(1, int(days)) - 1)
    elif start_day is None:
        end_day = end_day or today
        start_day = end_day - timedelta(days=max(1, int(days)) - 1)
    elif end_day is None:
        end_day = today

    assert start_day is not None and end_day is not None
    if start_day > end_day:
        raise ValueError("start_date must be on or before end_date")
    if (end_day - start_day).days + 1 > MAX_RANGE_DAYS:
        raise ValueError(f"date range cannot exceed {MAX_RANGE_DAYS} days")

    start_at = datetime.combine(start_day, time.min, tzinfo=timezone.utc)
    end_at = datetime.combine(end_day + timedelta(days=1), time.min, tzinfo=timezone.utc)
    return start_day, end_day, start_at, end_at


def _pct(part: int, whole: int) -> float:
    return round(part / whole * 100, 2) if whole else 0.0


def _uuid_or_none(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError):
        return None


def _category_key(value: Any) -> str:
    if isinstance(value, str) and value in KNOWN_TEMPLATE_CATEGORIES:
        return value
    return "other" if value else "custom"


def _category_label(key: str) -> str:
    return TEMPLATE_CATEGORY_LABELS.get(key, key.replace("_", " ").title())


def _resume_meta(row: Any) -> dict[str, Any]:
    selected_template_id = getattr(row, "selected_template_id", None)
    raw_category = getattr(row, "template_category", None)
    template_name = getattr(row, "template_name", None)
    if selected_template_id is None:
        category = "custom"
        template_key = "custom"
        template_label = TEMPLATE_CATEGORY_LABELS["custom"]
    else:
        category = raw_category if raw_category in KNOWN_TEMPLATE_CATEGORIES else "other"
        template_key = str(selected_template_id) if template_name else "unknown"
        template_label = str(template_name) if template_name else TEMPLATE_CATEGORY_LABELS["unknown"]
    return {
        "user_id": str(getattr(row, "user_id", "") or ""),
        "document_type": getattr(row, "document_type", None),
        "parent_resume_id": (str(row.parent_resume_id) if getattr(row, "parent_resume_id", None) else None),
        "category": category,
        "template_key": template_key,
        "template_label": template_label,
    }


def _new_segment(
    segments: dict[str, dict[str, dict[str, Any]]],
    dimension: str,
    key: str,
    label: str,
    category: str,
) -> dict[str, Any]:
    row = segments[dimension].get(key)
    if row is None:
        row = {
            "dimension": dimension,
            "key": key,
            "label": label,
            "category": category,
            "user_ids": set(),
            "academic_cv_creates": 0,
            "detection_hits": 0,
            "conversions": 0,
            "forced_conversions": 0,
        }
        segments[dimension][key] = row
    return row


def _segment_bump(
    segments: dict[str, dict[str, dict[str, Any]]],
    *,
    dimension: str,
    key: str,
    label: str,
    category: str,
    user_id: str,
    field: str,
    amount: int = 1,
) -> None:
    row = _new_segment(segments, dimension, key, label, category)
    row["user_ids"].add(user_id)
    row[field] += amount


def _render_breakdowns(
    segments: dict[str, dict[str, dict[str, Any]]],
) -> tuple[
    dict[str, list[dict[str, Any]]],
    dict[str, int],
    bool,
    int,
    list[str],
]:
    """Render template and category rows without enabling subtraction leaks.

    Templates are suppressed independently below the floor, then the smallest
    visible template in each affected category is withheld (and, matching the
    existing rule, the smallest visible template overall). Any category that
    contains a withheld template is withheld too, so category totals cannot be
    subtracted from visible template rows to recover a hidden template. Finally
    the original category-dimension complementary rule is applied.
    """

    categories = segments["template_category"]
    templates = segments["template"]

    primary_hidden_templates = {
        key for key, row in templates.items() if len(row["user_ids"]) < MIN_SEGMENT_SIZE
    }
    primary_hidden_categories = {
        key for key, row in categories.items() if len(row["user_ids"]) < MIN_SEGMENT_SIZE
    }

    hidden_templates = set(primary_hidden_templates)
    complementary_templates: set[str] = set()

    templates_by_category: dict[str, list[str]] = {}
    for key, row in templates.items():
        templates_by_category.setdefault(row["category"], []).append(key)

    for category_keys in templates_by_category.values():
        hidden_in_category = [
            key for key in category_keys if key in primary_hidden_templates
        ]
        visible_in_category = [
            key for key in category_keys if key not in primary_hidden_templates
        ]
        if hidden_in_category and visible_in_category:
            smallest = min(
                visible_in_category,
                key=lambda key: (len(templates[key]["user_ids"]), key),
            )
            hidden_templates.add(smallest)
            complementary_templates.add(smallest)

    if primary_hidden_templates:
        visible_templates = [
            key for key in templates if key not in hidden_templates
        ]
        if visible_templates:
            smallest = min(
                visible_templates,
                key=lambda key: (len(templates[key]["user_ids"]), key),
            )
            hidden_templates.add(smallest)
            complementary_templates.add(smallest)

    hidden_categories = set(primary_hidden_categories)
    complementary_categories: set[str] = set()
    if primary_hidden_categories:
        original_visible_categories = [
            key for key in categories if key not in primary_hidden_categories
        ]
        if original_visible_categories:
            smallest = min(
                original_visible_categories,
                key=lambda key: (len(categories[key]["user_ids"]), key),
            )
            hidden_categories.add(smallest)
            complementary_categories.add(smallest)

    for category_key, template_keys in templates_by_category.items():
        if category_key in categories and any(
            key in hidden_templates for key in template_keys
        ):
            if category_key not in hidden_categories:
                hidden_categories.add(category_key)
                complementary_categories.add(category_key)

    suppressed_cells = 0
    suppressed_cell_fields: list[str] = []

    def _emit(
        dimension: str,
        rows: dict[str, dict[str, Any]],
        hidden: set[str],
    ) -> list[dict[str, Any]]:
        nonlocal suppressed_cells
        emitted: list[dict[str, Any]] = []
        for key, row in rows.items():
            if key in hidden:
                continue
            emitted_row: dict[str, Any] = {
                "dimension": dimension,
                "key": key,
                "label": row["label"],
                "category": row["category"],
                "users": len(row["user_ids"]),
            }
            suppressed_fields: list[str] = []
            for field in (
                "academic_cv_creates",
                "detection_hits",
                "conversions",
                "forced_conversions",
            ):
                value = row[field]
                if (
                    type(value) is int
                    and 0 < value < MIN_SEGMENT_SIZE
                ):
                    value = None
                    suppressed_fields.append(field)
                    suppressed_cells += 1
                    suppressed_cell_fields.append(f"{dimension}:{key}:{field}")
                emitted_row[field] = value
            emitted_row["suppressed_fields"] = suppressed_fields
            emitted.append(emitted_row)
        emitted.sort(key=lambda item: (-item["users"], item["key"]))
        return emitted

    breakdowns = {
        "template_category": _emit(
            "template_category", categories, hidden_categories
        ),
        "template": _emit("template", templates, hidden_templates),
    }
    return (
        breakdowns,
        {
            "template_category": len(hidden_categories),
            "template": len(hidden_templates),
        },
        bool(complementary_categories or complementary_templates),
        suppressed_cells,
        suppressed_cell_fields,
    )


class AdminAcademicFunnelService:
    async def academic_funnel(
        self,
        db: AsyncSession,
        *,
        days: int = 30,
        start_date: date | str | None = None,
        end_date: date | str | None = None,
        plan: str | None = None,
        cohort: str | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        days = max(1, min(int(days), MAX_RANGE_DAYS))
        start_day, end_day, start_at, end_at = _resolve_range(days=days, start_date=start_date, end_date=end_date)
        plans = sorted({_plan_bucket(item) for item in _split_csv(plan)})
        cohorts = sorted({item.strip() for item in _split_csv(cohort) if item.strip()})
        for month in cohorts:
            _month_bounds(month)
        if len(plans) > MAX_PLAN_FILTERS:
            raise ValueError(f"at most {MAX_PLAN_FILTERS} plans can be selected")
        if len(cohorts) > MAX_COHORT_FILTERS:
            raise ValueError(f"at most {MAX_COHORT_FILTERS} cohorts can be selected")

        latest_subscription = (
            select(models.Subscription.user_id, models.Subscription.plan_id)
            .where(models.Subscription.status.in_(SUBSCRIPTION_STATUSES))
            .distinct(models.Subscription.user_id)
            .order_by(
                models.Subscription.user_id,
                models.Subscription.current_period_end.desc().nulls_last(),
                models.Subscription.created_at.desc(),
            )
            .subquery("academic_funnel_subscription")
        )
        plan_expr = func.lower(
            func.coalesce(
                latest_subscription.c.plan_id,
                User.subscription_plan,
                "free",
            )
        )

        user_conditions: list[Any] = [User.created_at < end_at]
        internal_user_filter = exclude_internal_user(User.id, include_internal=include_internal)
        if internal_user_filter is not None:
            user_conditions.append(internal_user_filter)
        if plans:
            requested_plan_values: set[str] = set()
            for selected in plans:
                if selected in PLAN_FAMILY_ALIASES.values():
                    requested_plan_values.update(
                        alias for alias, family in PLAN_FAMILY_ALIASES.items() if family == selected
                    )
                    requested_plan_values.add(selected)
                else:
                    requested_plan_values.add(selected)
            user_conditions.append(plan_expr.in_(sorted(requested_plan_values)))
        if cohorts:
            user_conditions.append(
                or_(
                    *[
                        (User.created_at >= bounds[0]) & (User.created_at < bounds[1])
                        for bounds in (_month_bounds(month) for month in cohorts)
                    ]
                )
            )

        audience_sq = (
            select(User.id)
            .select_from(User)
            .outerjoin(
                latest_subscription,
                latest_subscription.c.user_id == User.id,
            )
            .where(*user_conditions)
            .subquery("academic_funnel_audience")
        )
        audience_ids = select(audience_sq.c.id)
        audience_users = int((await db.execute(select(func.count()).select_from(audience_sq))).scalar() or 0)
        selected_range_days = (end_day - start_day).days + 1
        now = datetime.now(timezone.utc)

        response: dict[str, Any] = {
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
                "plan": plans or None,
                "cohort": cohorts or None,
                "timezone": "UTC",
            },
            "cohort": await cohort_context(db, include_internal=include_internal),
            "audience_users": audience_users,
            "minimum_segment_size": MIN_SEGMENT_SIZE,
            "suppressed": False,
            "suppressed_segments": {dimension: 0 for dimension in DIMENSIONS},
            "suppressed_cells": 0,
            "suppression": {
                "minimum_segment_size": MIN_SEGMENT_SIZE,
                "audience_suppressed": False,
                "suppressed_segments": {dimension: 0 for dimension in DIMENSIONS},
                "suppressed_cells": 0,
                "complementary_applied": False,
                "rule": (
                    f"Funnel, ORCID, post-conversion and breakdown values with "
                    f"1-{MIN_SEGMENT_SIZE - 1} users (or events for a cell) are "
                    "withheld. Template rows below the floor are withheld; the "
                    "smallest visible template in the same category and overall "
                    "is also withheld, and any category containing a withheld "
                    "template is withheld as well. Small category cohorts use the "
                    "same complementary rule. A filtered audience below the floor "
                    "withholds every metric."
                ),
            },
            "funnel": [],
            "orcid": {},
            "post_conversion": {},
            "breakdowns": {dimension: [] for dimension in DIMENSIONS},
            "reconciliation": {},
            "definitions": self._definitions(),
            "privacy": {
                "aggregate_only": True,
                "per_user_rows": False,
                "content_fields_read": [
                    "document type",
                    "conversion parent link",
                    "selected template category and name",
                    "record creation timestamp",
                    "analytics event action",
                    "optimization and compilation variant links and status",
                ],
                "content_fields_excluded": [
                    "publication bibliographic metadata",
                    "ORCID identifiers",
                    "resume document text",
                    "role descriptions",
                    "user identities and per-user rows",
                ],
                "publication_content_read": False,
                "orcid_identifiers_read": False,
                "sensitive_attributes_inferred": False,
            },
            "generated_at": now.isoformat(),
        }

        if audience_users == 0:
            response.update(self._empty_payload())
            response["reconciliation"] = {
                "source": "resumes + resume_templates + usage_analytics + optimizations + compilations",
                "suppressed": False,
                "audience_users": 0,
                "conversion_events": 0,
                "converted_variants": 0,
                "matched_events": 0,
                "unmatched_events": 0,
                "forced_events": 0,
                "parent_linked_events": 0,
                "template_linked_creates": 0,
                "manual_creates": 0,
                "unattributed_events": 0,
            }
            return response

        if audience_users < MIN_SEGMENT_SIZE:
            response["suppressed"] = True
            response["suppression"]["audience_suppressed"] = True
            response.update(self._suppressed_payload())
            response["reconciliation"] = {
                "source": "resumes + resume_templates + usage_analytics + optimizations + compilations",
                "suppressed": True,
            }
            return response

        internal_event_filter = exclude_internal_event(include_internal=include_internal)

        def _event_conditions(actions: tuple[str, ...]) -> list[Any]:
            conditions: list[Any] = [
                UsageAnalytics.created_at >= start_at,
                UsageAnalytics.created_at < end_at,
                UsageAnalytics.user_id.in_(audience_ids),
                UsageAnalytics.action.in_(actions),
            ]
            if internal_event_filter is not None:
                conditions.append(internal_event_filter)
            return conditions

        resume_rows = (
            await db.execute(
                select(
                    Resume.id,
                    Resume.user_id,
                    Resume.selected_template_id,
                    ResumeTemplate.category.label("template_category"),
                    ResumeTemplate.name.label("template_name"),
                )
                .select_from(Resume)
                .outerjoin(ResumeTemplate, ResumeTemplate.id == Resume.selected_template_id)
                .where(
                    Resume.document_type == "academic_cv",
                    Resume.created_at >= start_at,
                    Resume.created_at < end_at,
                    Resume.user_id.in_(audience_ids),
                )
            )
        ).all()

        resume_lookup: dict[str, dict[str, Any]] = {}
        creates_count = 0
        creates_users: set[str] = set()
        template_linked_creates = 0
        segments: dict[str, dict[str, dict[str, Any]]] = {dimension: {} for dimension in DIMENSIONS}

        for row in resume_rows:
            resume_id = str(row.id)
            user_id = str(row.user_id)
            meta = _resume_meta(row)
            resume_lookup[resume_id] = meta
            creates_count += 1
            creates_users.add(user_id)
            if row.selected_template_id is not None:
                template_linked_creates += 1
            category = meta["category"]
            _segment_bump(
                segments,
                dimension="template_category",
                key=category,
                label=_category_label(category),
                category=category,
                user_id=user_id,
                field="academic_cv_creates",
            )
            _segment_bump(
                segments,
                dimension="template",
                key=meta["template_key"],
                label=meta["template_label"],
                category=category,
                user_id=user_id,
                field="academic_cv_creates",
            )

        resume_id_expr = UsageAnalytics.event_metadata["resume_id"].as_string()
        # Deduplicate repeated report fetches per resume/user within the
        # period; page loads must not inflate the detection-hit count.
        detection_rows = (
            await db.execute(
                select(
                    resume_id_expr.label("resume_id"),
                    UsageAnalytics.user_id.label("user_id"),
                )
                .where(*_event_conditions((ACADEMIC_CV_DETECTED_ACTION,)))
                .distinct()
            )
        ).all()

        variant_id_expr = UsageAnalytics.event_metadata["variant_resume_id"].as_string()
        parent_id_expr = UsageAnalytics.event_metadata["parent_resume_id"].as_string()
        forced_expr = func.lower(func.coalesce(UsageAnalytics.event_metadata["forced"].as_string(), "false"))
        conversion_rows = (
            await db.execute(
                select(
                    UsageAnalytics.user_id.label("user_id"),
                    variant_id_expr.label("variant_id"),
                    parent_id_expr.label("parent_id"),
                    forced_expr.label("forced"),
                ).where(*_event_conditions((ACADEMIC_CV_CONVERTED_ACTION,)))
            )
        ).all()

        orcid_rows = (
            await db.execute(
                select(
                    UsageAnalytics.action.label("action"),
                    UsageAnalytics.user_id.label("user_id"),
                    func.count(UsageAnalytics.id).label("events"),
                )
                .where(*_event_conditions((ORCID_IMPORT_SUCCEEDED_ACTION, ORCID_IMPORT_FAILED_ACTION)))
                .group_by(UsageAnalytics.action, UsageAnalytics.user_id)
            )
        ).all()

        insert_rows = (
            await db.execute(
                select(
                    UsageAnalytics.user_id.label("user_id"),
                    func.count(UsageAnalytics.id).label("events"),
                )
                .where(*_event_conditions((PUBLICATION_INSERTED_ACTION,)))
                .group_by(UsageAnalytics.user_id)
            )
        ).all()

        unattributed_conditions: list[Any] = [
            UsageAnalytics.created_at >= start_at,
            UsageAnalytics.created_at < end_at,
            UsageAnalytics.user_id.is_(None),
            UsageAnalytics.action.in_(sorted(ACADEMIC_FUNNEL_ACTIONS)),
        ]
        if internal_event_filter is not None:
            unattributed_conditions.append(internal_event_filter)
        unattributed_events = int(
            (await db.execute(select(func.count(UsageAnalytics.id)).where(*unattributed_conditions))).scalar() or 0
        )

        referenced_resume_ids: set[str] = {
            resume_id
            for row in detection_rows
            for resume_id in (_uuid_or_none(row.resume_id),)
            if resume_id is not None
        }
        for row in conversion_rows:
            for value in (row.variant_id, row.parent_id):
                resume_id = _uuid_or_none(value)
                if resume_id is not None:
                    referenced_resume_ids.add(resume_id)
        missing_ids = sorted(referenced_resume_ids - set(resume_lookup))
        if missing_ids:
            lookup_rows = (
                await db.execute(
                    select(
                        Resume.id,
                        Resume.user_id,
                        Resume.document_type,
                        Resume.parent_resume_id,
                        Resume.selected_template_id,
                        ResumeTemplate.category.label("template_category"),
                        ResumeTemplate.name.label("template_name"),
                    )
                    .select_from(Resume)
                    .outerjoin(
                        ResumeTemplate,
                        ResumeTemplate.id == Resume.selected_template_id,
                    )
                    .where(Resume.id.in_(missing_ids))
                )
            ).all()
            for row in lookup_rows:
                resume_lookup[str(row.id)] = _resume_meta(row)

        detection_count = 0
        detection_users: set[str] = set()
        for row in detection_rows:
            user_id = str(row.user_id)
            detection_count += 1
            detection_users.add(user_id)
            resume_id = _uuid_or_none(row.resume_id)
            meta = resume_lookup.get(resume_id) if resume_id else None
            category = meta["category"] if meta else "unknown"
            template_key = meta["template_key"] if meta else "unknown"
            template_label = meta["template_label"] if meta else TEMPLATE_CATEGORY_LABELS["unknown"]
            _segment_bump(
                segments,
                dimension="template_category",
                key=category,
                label=_category_label(category),
                category=category,
                user_id=user_id,
                field="detection_hits",
                amount=1,
            )
            _segment_bump(
                segments,
                dimension="template",
                key=template_key,
                label=template_label,
                category=category,
                user_id=user_id,
                field="detection_hits",
                amount=1,
            )

        conversion_count = 0
        conversion_users: set[str] = set()
        forced_count = 0
        forced_users: set[str] = set()
        parent_linked_events = 0
        matched_events = 0
        matched_variant_ids: set[str] = set()
        variant_owner_map: dict[str, str] = {}

        for row in conversion_rows:
            user_id = str(row.user_id)
            variant_id = _uuid_or_none(row.variant_id)
            parent_id = _uuid_or_none(row.parent_id)
            forced = str(row.forced or "").lower() in {"true", "1", "yes", "t"}
            conversion_count += 1
            conversion_users.add(user_id)
            if forced:
                forced_count += 1
                forced_users.add(user_id)
            if parent_id is not None:
                parent_linked_events += 1

            parent_meta = resume_lookup.get(parent_id) if parent_id else None
            variant_meta = resume_lookup.get(variant_id) if variant_id else None
            meta = parent_meta or variant_meta
            category = meta["category"] if meta else "unknown"
            template_key = meta["template_key"] if meta else "unknown"
            template_label = meta["template_label"] if meta else TEMPLATE_CATEGORY_LABELS["unknown"]
            _segment_bump(
                segments,
                dimension="template_category",
                key=category,
                label=_category_label(category),
                category=category,
                user_id=user_id,
                field="conversions",
            )
            _segment_bump(
                segments,
                dimension="template",
                key=template_key,
                label=template_label,
                category=category,
                user_id=user_id,
                field="conversions",
            )
            if forced:
                _segment_bump(
                    segments,
                    dimension="template_category",
                    key=category,
                    label=_category_label(category),
                    category=category,
                    user_id=user_id,
                    field="forced_conversions",
                )
                _segment_bump(
                    segments,
                    dimension="template",
                    key=template_key,
                    label=template_label,
                    category=category,
                    user_id=user_id,
                    field="forced_conversions",
                )

            if (
                variant_meta is not None
                and variant_id is not None
                and variant_meta.get("document_type") == "resume"
                and variant_meta.get("user_id") == user_id
                and (parent_id is None or variant_meta.get("parent_resume_id") == parent_id)
            ):
                matched_events += 1
                matched_variant_ids.add(variant_id)
                variant_owner_map[variant_id] = user_id

        orcid_success_count = 0
        orcid_success_users: set[str] = set()
        orcid_failure_count = 0
        orcid_failure_users: set[str] = set()
        for row in orcid_rows:
            user_id = str(row.user_id)
            events = int(row.events or 0)
            if str(row.action) == ORCID_IMPORT_SUCCEEDED_ACTION:
                orcid_success_count += events
                orcid_success_users.add(user_id)
            else:
                orcid_failure_count += events
                orcid_failure_users.add(user_id)

        insert_count = 0
        insert_users: set[str] = set()
        for row in insert_rows:
            user_id = str(row.user_id)
            events = int(row.events or 0)
            insert_count += events
            insert_users.add(user_id)

        optimized_variant_ids: set[str] = set()
        completed_variant_ids: set[str] = set()
        failed_compile_variant_ids: set[str] = set()
        if matched_variant_ids:
            optimized_variant_ids = {
                str(row[0])
                for row in (
                    await db.execute(
                        select(func.distinct(Optimization.resume_id)).where(
                            Optimization.resume_id.in_(sorted(matched_variant_ids)),
                            Optimization.created_at < end_at,
                        )
                    )
                ).all()
                if row[0] is not None
            }
            compilation_rows = (
                await db.execute(
                    select(
                        Compilation.resume_id,
                        Compilation.status,
                    )
                    .where(
                        Compilation.resume_id.in_(sorted(matched_variant_ids)),
                        Compilation.created_at < end_at,
                        Compilation.status.in_(("completed", "failed")),
                    )
                    .distinct()
                )
            ).all()
            for row in compilation_rows:
                resume_id = str(row.resume_id)
                if str(row.status) == "completed":
                    completed_variant_ids.add(resume_id)
                elif str(row.status) == "failed":
                    failed_compile_variant_ids.add(resume_id)

        def _users_for_variants(variant_ids: set[str]) -> set[str]:
            return {variant_owner_map[variant_id] for variant_id in variant_ids if variant_id in variant_owner_map}

        (
            breakdowns,
            suppressed_segments,
            complementary_applied,
            suppressed_cells,
            suppressed_cell_fields,
        ) = _render_breakdowns(segments)

        audience = audience_users

        def _stage(
            key: str,
            label: str,
            count: int,
            users: set[str],
        ) -> dict[str, Any]:
            user_count = len(users)
            suppressed = 0 < user_count < MIN_SEGMENT_SIZE
            return {
                "key": key,
                "label": label,
                "count": None if suppressed else count,
                "users": None if suppressed else user_count,
                "penetration": None if suppressed else _pct(user_count, audience),
                "suppressed": suppressed,
            }

        creates_stage = _stage(
            "academic_cv_creates", "Academic CV creates", creates_count, creates_users
        )
        detection_stage = _stage(
            "detection_hits", "Detection hits", detection_count, detection_users
        )
        conversions_stage = _stage(
            "conversions",
            "Conversions to industry",
            conversion_count,
            conversion_users,
        )
        forced_users_count = len(forced_users)
        forced_suppressed = conversions_stage["suppressed"] or (
            0 < forced_users_count < MIN_SEGMENT_SIZE
        )
        conversions_stage["forced_count"] = (
            None if forced_suppressed else forced_count
        )
        conversions_stage["forced_users"] = (
            None if forced_suppressed else forced_users_count
        )
        conversions_stage["forced_suppressed"] = forced_suppressed
        orcid_stage = _stage(
            "orcid_imports", "ORCID imports", orcid_success_count, orcid_success_users
        )
        inserts_stage = _stage(
            "publication_inserts",
            "Publication inserts",
            insert_count,
            insert_users,
        )
        funnel = [
            creates_stage,
            detection_stage,
            conversions_stage,
            orcid_stage,
            inserts_stage,
        ]
        response["funnel"] = funnel

        orcid_imports_suppressed = 0 < len(orcid_success_users) < MIN_SEGMENT_SIZE
        orcid_failures_suppressed = 0 < len(orcid_failure_users) < MIN_SEGMENT_SIZE
        orcid_rate_suppressed = orcid_imports_suppressed or orcid_failures_suppressed
        orcid_suppressed_fields: list[str] = []
        if orcid_imports_suppressed:
            orcid_suppressed_fields.extend(["imports", "import_users"])
        if orcid_failures_suppressed:
            orcid_suppressed_fields.extend(["failed_fetches", "failed_fetch_users"])
        if orcid_rate_suppressed:
            orcid_suppressed_fields.append("failure_rate")
        response["orcid"] = {
            "imports": None if orcid_imports_suppressed else orcid_success_count,
            "import_users": None if orcid_imports_suppressed else len(orcid_success_users),
            "failed_fetches": None if orcid_failures_suppressed else orcid_failure_count,
            "failed_fetch_users": (
                None if orcid_failures_suppressed else len(orcid_failure_users)
            ),
            "failure_rate": (
                None
                if orcid_rate_suppressed
                else _pct(
                    orcid_failure_count,
                    orcid_success_count + orcid_failure_count,
                )
            ),
            "suppressed": bool(orcid_suppressed_fields),
            "suppressed_fields": orcid_suppressed_fields,
        }

        converted_users = _users_for_variants(matched_variant_ids)
        converted_user_count = len(converted_users)
        converted_suppressed = 0 < converted_user_count < MIN_SEGMENT_SIZE
        optimized_users = _users_for_variants(optimized_variant_ids)
        compiled_users = _users_for_variants(completed_variant_ids)
        optimized_suppressed = (
            converted_suppressed or 0 < len(optimized_users) < MIN_SEGMENT_SIZE
        )
        compiled_suppressed = (
            converted_suppressed or 0 < len(compiled_users) < MIN_SEGMENT_SIZE
        )
        failed_compile_suppressed = converted_suppressed or (
            0 < len(failed_compile_variant_ids) < MIN_SEGMENT_SIZE
        )
        post_suppressed_fields: list[str] = []
        if converted_suppressed:
            post_suppressed_fields.extend(["converted_variants", "converted_users"])
        if optimized_suppressed:
            post_suppressed_fields.extend(
                ["variants_optimized", "variants_optimized_users", "optimization_rate"]
            )
        if compiled_suppressed:
            post_suppressed_fields.extend(
                ["variants_compiled", "variants_compiled_users", "compile_success_rate"]
            )
        if failed_compile_suppressed:
            post_suppressed_fields.append("variants_with_failed_compile")
        response["post_conversion"] = {
            "converted_variants": (
                None if converted_suppressed else len(matched_variant_ids)
            ),
            "converted_users": (
                None if converted_suppressed else converted_user_count
            ),
            "variants_optimized": (
                None if optimized_suppressed else len(optimized_variant_ids)
            ),
            "variants_optimized_users": (
                None if optimized_suppressed else len(optimized_users)
            ),
            "variants_compiled": (
                None if compiled_suppressed else len(completed_variant_ids)
            ),
            "variants_compiled_users": (
                None if compiled_suppressed else len(compiled_users)
            ),
            "variants_with_failed_compile": (
                None if failed_compile_suppressed else len(failed_compile_variant_ids)
            ),
            "optimization_rate": (
                None
                if optimized_suppressed
                else _pct(len(optimized_variant_ids), len(matched_variant_ids))
            ),
            "compile_success_rate": (
                None
                if compiled_suppressed
                else _pct(len(completed_variant_ids), len(matched_variant_ids))
            ),
            "suppressed": bool(post_suppressed_fields),
            "suppressed_fields": post_suppressed_fields,
        }
        response["breakdowns"] = breakdowns
        response["suppressed_segments"] = suppressed_segments
        response["suppressed_cells"] = suppressed_cells
        response["suppression"]["suppressed_segments"] = suppressed_segments
        response["suppression"]["suppressed_cells"] = suppressed_cells
        response["suppression"]["complementary_applied"] = complementary_applied

        reconciliation_raw: dict[str, Any] = {
            "conversion_events": conversion_count,
            "converted_variants": len(matched_variant_ids),
            "matched_events": matched_events,
            "unmatched_events": max(0, conversion_count - matched_events),
            "forced_events": forced_count,
            "parent_linked_events": parent_linked_events,
            "template_linked_creates": template_linked_creates,
            "manual_creates": max(0, creates_count - template_linked_creates),
            "unattributed_events": unattributed_events,
        }
        suppressed_reconciliation_fields: list[str] = []
        reconciliation: dict[str, Any] = {
            "source": "resumes + resume_templates + usage_analytics + optimizations + compilations",
            "suppressed": False,
            "audience_users": audience_users,
        }
        for key, value in reconciliation_raw.items():
            if type(value) is int and 0 < value < MIN_SEGMENT_SIZE:
                reconciliation[key] = None
                suppressed_reconciliation_fields.append(key)
            else:
                reconciliation[key] = value
        reconciliation["suppressed_fields"] = suppressed_reconciliation_fields
        response["reconciliation"] = reconciliation
        return response

    @staticmethod
    def _empty_payload() -> dict[str, Any]:
        return {
            "funnel": [
                {
                    "key": key,
                    "label": label,
                    "count": 0,
                    "users": 0,
                    "penetration": 0.0,
                    "suppressed": False,
                    **(
                        {
                            "forced_count": 0,
                            "forced_users": 0,
                            "forced_suppressed": False,
                        }
                        if key == "conversions"
                        else {}
                    ),
                }
                for key, label in (
                    ("academic_cv_creates", "Academic CV creates"),
                    ("detection_hits", "Detection hits"),
                    ("conversions", "Conversions to industry"),
                    ("orcid_imports", "ORCID imports"),
                    ("publication_inserts", "Publication inserts"),
                )
            ],
            "orcid": {
                "imports": 0,
                "import_users": 0,
                "failed_fetches": 0,
                "failed_fetch_users": 0,
                "failure_rate": 0.0,
                "suppressed": False,
                "suppressed_fields": [],
            },
            "post_conversion": {
                "converted_variants": 0,
                "converted_users": 0,
                "variants_optimized": 0,
                "variants_optimized_users": 0,
                "variants_compiled": 0,
                "variants_compiled_users": 0,
                "variants_with_failed_compile": 0,
                "optimization_rate": 0.0,
                "compile_success_rate": 0.0,
                "suppressed": False,
                "suppressed_fields": [],
            },
        }

    @staticmethod
    def _suppressed_payload() -> dict[str, Any]:
        return {
            "funnel": [
                {
                    "key": key,
                    "label": label,
                    "count": None,
                    "users": None,
                    "penetration": None,
                    "suppressed": True,
                    **(
                        {
                            "forced_count": None,
                            "forced_users": None,
                            "forced_suppressed": True,
                        }
                        if key == "conversions"
                        else {}
                    ),
                }
                for key, label in (
                    ("academic_cv_creates", "Academic CV creates"),
                    ("detection_hits", "Detection hits"),
                    ("conversions", "Conversions to industry"),
                    ("orcid_imports", "ORCID imports"),
                    ("publication_inserts", "Publication inserts"),
                )
            ],
            "orcid": {
                "imports": None,
                "import_users": None,
                "failed_fetches": None,
                "failed_fetch_users": None,
                "failure_rate": None,
                "suppressed": True,
                "suppressed_fields": [
                    "imports",
                    "import_users",
                    "failed_fetches",
                    "failed_fetch_users",
                    "failure_rate",
                ],
            },
            "post_conversion": {
                "converted_variants": None,
                "converted_users": None,
                "variants_optimized": None,
                "variants_optimized_users": None,
                "variants_compiled": None,
                "variants_compiled_users": None,
                "variants_with_failed_compile": None,
                "optimization_rate": None,
                "compile_success_rate": None,
                "suppressed": True,
                "suppressed_fields": [
                    "converted_variants",
                    "converted_users",
                    "variants_optimized",
                    "variants_optimized_users",
                    "variants_compiled",
                    "variants_compiled_users",
                    "variants_with_failed_compile",
                    "optimization_rate",
                    "compile_success_rate",
                ],
            },
        }

    @staticmethod
    def _definitions() -> dict[str, str]:
        return {
            "academic_cv_creates": (
                "Resumes created in the period with document type academic CV. "
                "Template category comes from the selected template."
            ),
            "detection_hits": (
                "Unique academic CV detections per resume and user in the period; "
                "repeated report page fetches for the same resume are deduplicated."
            ),
            "conversions": (
                "Recorded academic-CV-to-industry conversion events in the period, "
                "reconciled with the created industry resume variant and its parent "
                "resume link. Forced conversions are included and reported separately."
            ),
            "orcid_imports": (
                "Successful ORCID publication fetches from the publications panel "
                "or reference manager. No ORCID iD or publication metadata is stored."
            ),
            "failed_orcid_fetches": (
                "Failed ORCID fetches (invalid identifier, not found, upstream error "
                "or budget). Only a bounded surface/reason label is stored."
            ),
            "publication_inserts": (
                "Publication-section or ORCID-entry inserts into a document reported "
                "by the editor. Only the surface and count are stored."
            ),
            "post_conversion": (
                "Matched conversion variants that have at least one optimization row "
                "or a completed/failed compilation row up to the end of the period."
            ),
            "suppression": (
                f"Funnel, ORCID, post-conversion and breakdown cells with "
                f"1-{MIN_SEGMENT_SIZE - 1} users or events are withheld. Template "
                "and category rows below five distinct users are withheld. Within "
                "an affected category and across the template dimension, the "
                "smallest visible row is also withheld; any category containing a "
                "withheld template is withheld too. A filtered audience below the "
                "floor withholds every metric."
            ),
        }


admin_academic_funnel_service = AdminAcademicFunnelService()
