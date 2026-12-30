"""Consent-gated first-party survey/experiment exposure and completion records.

Issue #2167 asks for PostHog surveys and experiments admin controls plus
exposure/completion visibility with sample size. PostHog remains the source of
truth for configured surveys/experiments, while this module keeps an
aggregate-only first-party ledger in the existing ``usage_analytics`` JSONB
column so no database migration is required and admin sample sizes still load
when PostHog is temporarily unavailable.

Privacy boundary
----------------
* Capture is authenticated and requires the latest first-party analytics
  consent decision for the supplied opaque browser id to be ``granted``.
* Only a bounded item type/id, event name, optional registered feature key,
  allowlisted surface, optional numeric survey score (0-10) and a
  server-derived plan family are stored. The opaque consent id is verified and
  never stored. No email, name, document text, prompt, token, IP address, user
  agent or free-text survey response is accepted or returned.
* Exposure/completion/dismissal rows dedupe per authenticated subject, item and
  UTC calendar day with an advisory transaction lock, so retries and remounts
  cannot inflate the sample.
* The admin report is aggregate-only: distinct-subject counts, plan/feature
  breakdowns and a numeric score average. Every count of 1-4 is withheld and a
  sample below five is explicitly suppressed.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import PLAN_FAMILY_ALIASES, resolve_plan_family
from ..core.feature_registry import PLAN_FAMILIES
from ..database import models
from .analytics_vocabulary import is_allowed_feature_label
from .consent_analytics_service import (
    CONSENT_ACTIONS,
    DECISION_BY_ACTION,
    normalize_identifier,
)

UsageAnalytics = models.UsageAnalytics
User = models.User

MIN_SAMPLE = 5
MIN_GROUP_SIZE = 5
MAX_REPORT_DAYS = 90
MAX_EVENT_ROWS = 200_000
MAX_REPORT_ITEMS = 200

ITEM_TYPES: tuple[str, ...] = ("survey", "experiment")
EVENT_TYPES: tuple[str, ...] = ("exposure", "completion", "dismissal")
SURVEY_SURFACES: tuple[str, ...] = (
    "app",
    "dashboard",
    "tracker",
    "settings",
    "templates",
    "billing",
    "pricing",
    "byok",
    "account",
    "admin",
    "other",
)

ACTION_BY_EVENT: dict[tuple[str, str], str] = {
    ("survey", "exposure"): "posthog_survey_exposed",
    ("survey", "completion"): "posthog_survey_completed",
    ("survey", "dismissal"): "posthog_survey_dismissed",
    ("experiment", "exposure"): "posthog_experiment_exposed",
    ("experiment", "completion"): "posthog_experiment_completed",
}
EVENT_BY_ACTION: dict[str, tuple[str, str]] = {
    action: key for key, action in ACTION_BY_EVENT.items()
}
ALL_ACTIONS: tuple[str, ...] = tuple(ACTION_BY_EVENT.values())
RESOURCE_TYPE = "posthog_survey_experiment"
SOURCE = "first_party_posthog_controls"

_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class SurveyExperimentEventError(ValueError):
    """Validation/domain error mapped to a 422 by the route."""


class SurveyExperimentConsentRequired(ValueError):
    """Raised when no current first-party analytics grant covers the visitor."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _normalize_item_id(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        raise SurveyExperimentEventError("item_id must be a bounded identifier")
    raw = str(value).strip()
    if not _ITEM_ID_RE.fullmatch(raw):
        raise SurveyExperimentEventError("item_id must be a bounded identifier")
    return raw


def normalize_item_type(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw not in ITEM_TYPES:
        raise SurveyExperimentEventError("item_type must be survey or experiment")
    return raw


def normalize_event_name(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw not in EVENT_TYPES:
        raise SurveyExperimentEventError(
            "event must be exposure, completion or dismissal"
        )
    return raw


def normalize_surface(value: Any) -> str | None:
    if value is None:
        return None
    raw = str(value).strip().lower()
    if raw not in SURVEY_SURFACES:
        raise SurveyExperimentEventError("surface is not allowlisted")
    return raw


def normalize_feature_key(value: Any) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if not is_allowed_feature_label(raw):
        raise SurveyExperimentEventError("feature_key is not a registered feature")
    return raw


def normalize_score(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise SurveyExperimentEventError("score must be an integer between 0 and 10")
    if value < 0 or value > 10:
        raise SurveyExperimentEventError("score must be an integer between 0 and 10")
    return value


async def _latest_consent_decision(db: AsyncSession, anonymous_id: str) -> str | None:
    action = (
        await db.execute(
            select(UsageAnalytics.action)
            .where(
                UsageAnalytics.action.in_(tuple(CONSENT_ACTIONS.values())),
                UsageAnalytics.event_metadata["anonymous_id"].as_string() == anonymous_id,
            )
            .order_by(UsageAnalytics.created_at.desc(), UsageAnalytics.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return DECISION_BY_ACTION.get(action) if action else None


async def _plan_family_for_user(db: AsyncSession, user_id: str) -> str:
    plan = (
        await db.execute(select(User.subscription_plan).where(User.id == user_id))
    ).scalar_one_or_none()
    return resolve_plan_family(plan)


async def record_event(
    db: AsyncSession,
    *,
    user_id: str,
    anonymous_id: Any,
    item_type: Any,
    item_id: Any,
    event: Any,
    feature_key: Any = None,
    surface: Any = None,
    score: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Persist one consent-covered exposure/completion/dismissal record."""

    canonical_anonymous_id = normalize_identifier(anonymous_id)
    if canonical_anonymous_id is None:
        raise SurveyExperimentEventError(
            "anonymous_id must be a bounded opaque identifier"
        )
    normalized_type = normalize_item_type(item_type)
    normalized_id = _normalize_item_id(item_id)
    normalized_event = normalize_event_name(event)
    if (normalized_type, normalized_event) not in ACTION_BY_EVENT:
        raise SurveyExperimentEventError(
            "dismissal is only recorded for surveys"
        )
    normalized_feature = normalize_feature_key(feature_key)
    normalized_surface = normalize_surface(surface)
    normalized_score = normalize_score(score)
    if normalized_score is not None and (
        normalized_type != "survey" or normalized_event != "completion"
    ):
        raise SurveyExperimentEventError(
            "score is only accepted for survey completions"
        )
    action = ACTION_BY_EVENT[(normalized_type, normalized_event)]

    decision = await _latest_consent_decision(db, canonical_anonymous_id)
    if decision != "granted":
        raise SurveyExperimentConsentRequired("analytics consent is required")

    current = now or _now()
    window = current.astimezone(timezone.utc).date().isoformat()
    plan_family = await _plan_family_for_user(db, user_id)

    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {
            "key": (
                f"posthog-controls:{user_id}:{normalized_type}:"
                f"{normalized_id}:{normalized_event}:{window}"
            )
        },
    )
    existing = (
        await db.execute(
            select(UsageAnalytics.id)
            .where(
                UsageAnalytics.action == action,
                UsageAnalytics.user_id == user_id,
                UsageAnalytics.event_metadata["item_type"].as_string()
                == normalized_type,
                UsageAnalytics.event_metadata["item_id"].as_string() == normalized_id,
                UsageAnalytics.event_metadata["event"].as_string()
                == normalized_event,
                UsageAnalytics.event_metadata["window"].as_string() == window,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        await db.commit()
        return {"accepted": 0, "duplicate": 1, "window": window}

    metadata: dict[str, Any] = {
        "item_type": normalized_type,
        "item_id": normalized_id,
        "event": normalized_event,
        "plan_family": plan_family,
        "window": window,
        "source": SOURCE,
    }
    if normalized_feature is not None:
        metadata["feature_key"] = normalized_feature
    if normalized_surface is not None:
        metadata["surface"] = normalized_surface
    if normalized_score is not None:
        metadata["score"] = normalized_score
    db.add(
        UsageAnalytics(
            user_id=user_id,
            device_fingerprint=None,
            action=action,
            resource_type=RESOURCE_TYPE,
            event_metadata=metadata,
            ip_address=None,
            user_agent=None,
            created_at=current,
        )
    )
    await db.commit()
    return {"accepted": 1, "duplicate": 0, "window": window}


def _suppressed_count(value: int) -> tuple[int | None, bool]:
    if 0 < value < MIN_SAMPLE:
        return None, True
    return value, False


def _coerce_aware(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _bounded_plan(value: Any) -> str:
    if isinstance(value, str) and value in PLAN_FAMILIES:
        return value
    if isinstance(value, str):
        mapped = PLAN_FAMILY_ALIASES.get(value.strip().lower())
        if mapped in PLAN_FAMILIES:
            return mapped
    return "unknown"


async def sample_report(
    db: AsyncSession,
    *,
    days: int = 30,
    item_type: str | None = None,
    item_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return aggregate exposure/completion samples with five-user suppression."""

    if isinstance(days, bool) or not isinstance(days, int) or days < 1 or days > MAX_REPORT_DAYS:
        raise SurveyExperimentEventError(
            f"days must be an integer between 1 and {MAX_REPORT_DAYS}"
        )
    normalized_type = normalize_item_type(item_type) if item_type else None
    normalized_id = _normalize_item_id(item_id) if item_id else None
    current = now or _now()
    if current.tzinfo is None or current.utcoffset() is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    start = current - timedelta(days=days)

    rows = (
        await db.execute(
            select(
                UsageAnalytics.action,
                UsageAnalytics.user_id,
                UsageAnalytics.created_at,
                UsageAnalytics.event_metadata,
            )
            .where(
                UsageAnalytics.action.in_(ALL_ACTIONS),
                UsageAnalytics.user_id.is_not(None),
                UsageAnalytics.created_at >= start,
                UsageAnalytics.created_at < current,
            )
            .order_by(UsageAnalytics.created_at, UsageAnalytics.id)
            .limit(MAX_EVENT_ROWS)
        )
    ).all()

    # item_key -> event -> set[subject]
    subjects: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(
        lambda: {event: set() for event in EVENT_TYPES}
    )
    plans: dict[tuple[str, str], dict[str, dict[str, set[str]]]] = defaultdict(
        lambda: defaultdict(lambda: {event: set() for event in EVENT_TYPES})
    )
    features: dict[tuple[str, str], dict[str, dict[str, set[str]]]] = defaultdict(
        lambda: defaultdict(lambda: {event: set() for event in EVENT_TYPES})
    )
    scores: dict[tuple[str, str], list[int]] = defaultdict(list)
    last_seen: dict[tuple[str, str], datetime] = {}

    for action, user_id, created_at, metadata in rows:
        key_info = EVENT_BY_ACTION.get(str(action))
        if key_info is None or user_id is None:
            continue
        if not isinstance(metadata, Mapping):
            continue
        derived_type, derived_event = key_info
        if normalized_type and derived_type != normalized_type:
            continue
        raw_item_id = metadata.get("item_id")
        if not isinstance(raw_item_id, str) or not _ITEM_ID_RE.fullmatch(raw_item_id):
            continue
        if normalized_id and raw_item_id != normalized_id:
            continue
        item_key = (derived_type, raw_item_id)
        subject = str(user_id)
        subjects[item_key][derived_event].add(subject)
        plan = _bounded_plan(metadata.get("plan_family"))
        plans[item_key][plan][derived_event].add(subject)
        raw_feature = metadata.get("feature_key")
        if isinstance(raw_feature, str) and is_allowed_feature_label(raw_feature):
            features[item_key][raw_feature][derived_event].add(subject)
        if derived_type == "survey" and derived_event == "completion":
            raw_score = metadata.get("score")
            if (
                isinstance(raw_score, int)
                and not isinstance(raw_score, bool)
                and 0 <= raw_score <= 10
            ):
                scores[item_key].append(raw_score)
        when = _coerce_aware(created_at)
        if when is not None:
            previous = last_seen.get(item_key)
            if previous is None or when > previous:
                last_seen[item_key] = when

    items: list[dict[str, Any]] = []
    suppressed_items = 0
    for item_key in sorted(subjects)[:MAX_REPORT_ITEMS]:
        derived_type, raw_item_id = item_key
        event_subjects = subjects[item_key]
        raw_counts = {
            event: len(event_subjects.get(event, set())) for event in EVENT_TYPES
        }
        visible_counts: dict[str, int | None] = {}
        any_suppressed = False
        for event in EVENT_TYPES:
            visible, suppressed = _suppressed_count(raw_counts[event])
            visible_counts[event] = visible
            any_suppressed = any_suppressed or suppressed

        exposures_raw = raw_counts["exposure"]
        completions_raw = raw_counts["completion"]
        minimum_sample_met = exposures_raw >= MIN_SAMPLE
        completion_rate: float | None = None
        if minimum_sample_met:
            completed_visible, completed_suppressed = _suppressed_count(completions_raw)
            if not completed_suppressed and completed_visible is not None:
                completion_rate = round(
                    (completions_raw / exposures_raw) * 100.0, 2
                )

        plan_rows: list[dict[str, Any]] = []
        for plan in sorted(plans[item_key]):
            event_sets = plans[item_key][plan]
            raw_exposure = len(event_sets["exposure"])
            raw_completion = len(event_sets["completion"])
            row_suppressed = False
            plan_visible: dict[str, int | None] = {}
            for event in EVENT_TYPES:
                visible, suppressed = _suppressed_count(len(event_sets[event]))
                plan_visible[event] = visible
                row_suppressed = row_suppressed or suppressed
            plan_rows.append(
                {
                    "plan_family": plan,
                    "exposure": plan_visible["exposure"],
                    "completion": plan_visible["completion"],
                    "dismissal": plan_visible["dismissal"],
                    "raw_present": raw_exposure + raw_completion > 0,
                    "suppressed": row_suppressed,
                }
            )

        feature_rows: list[dict[str, Any]] = []
        for feature in sorted(features[item_key]):
            event_sets = features[item_key][feature]
            row_suppressed = False
            feature_visible: dict[str, int | None] = {}
            for event in EVENT_TYPES:
                visible, suppressed = _suppressed_count(len(event_sets[event]))
                feature_visible[event] = visible
                row_suppressed = row_suppressed or suppressed
            feature_rows.append(
                {
                    "feature_key": feature,
                    "exposure": feature_visible["exposure"],
                    "completion": feature_visible["completion"],
                    "dismissal": feature_visible["dismissal"],
                    "suppressed": row_suppressed,
                }
            )

        score_values = scores.get(item_key, [])
        score_avg: float | None = None
        if len(score_values) >= MIN_SAMPLE:
            score_avg = round(sum(score_values) / len(score_values), 2)
        if any_suppressed:
            suppressed_items += 1
        items.append(
            {
                "item_type": derived_type,
                "item_id": raw_item_id,
                "sample_size": visible_counts["exposure"],
                "exposures": visible_counts["exposure"],
                "completions": visible_counts["completion"],
                "dismissals": visible_counts["dismissal"],
                "completion_rate_pct": completion_rate,
                "minimum_sample": MIN_SAMPLE,
                "minimum_sample_met": minimum_sample_met,
                "suppressed": any_suppressed,
                "plans": plan_rows,
                "features": feature_rows,
                "score_avg": score_avg,
                "scores_suppressed": bool(score_values) and score_avg is None,
                "last_recorded_at": _iso(last_seen.get(item_key)),
            }
        )

    return {
        "days": days,
        "period": {
            "start": start.isoformat(),
            "end": current.isoformat(),
            "timezone": "UTC",
        },
        "minimum_sample": MIN_SAMPLE,
        "items": items,
        "item_count": len(items),
        "suppressed_items": suppressed_items,
        "truncated": len(subjects) > MAX_REPORT_ITEMS,
        "row_level_fields_withheld": [
            "user_id",
            "anonymous_id",
            "email",
            "name",
            "free_text",
        ],
        "generated_at": current.isoformat(),
    }


# Re-exported for routes/tests that want the canonical definitions.
__all__: Sequence[str] = (
    "ALL_ACTIONS",
    "EVENT_TYPES",
    "ITEM_TYPES",
    "MIN_SAMPLE",
    "SURVEY_SURFACES",
    "SurveyExperimentConsentRequired",
    "SurveyExperimentEventError",
    "record_event",
    "sample_report",
)
