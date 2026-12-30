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
* Only a bounded item type/id from the registered survey/experiment catalog,
  event name, optional registered feature key, allowlisted surface, optional
  numeric survey score (0-10) and a server-derived plan family are stored. A
  pseudonymous one-way subject key is stored for distinct-subject counting; the
  raw account id and the opaque consent id are never stored in the ledger
  metadata. No email, name, document text, prompt, token, IP address, user
  agent or free-text survey response is accepted or returned.
* Exposure/completion/dismissal rows dedupe per authenticated subject, item and
  UTC calendar day with an advisory transaction lock, so retries and remounts
  cannot inflate the sample.
* The admin report is aggregate-only: distinct-subject counts, plan/feature
  breakdowns and a numeric score average over distinct respondents. Every count
  of 1-4 is withheld, complementary suppression hides secondary groups so a
  hidden group cannot be recovered by subtracting visible groups from the
  total, and a sample below five is explicitly suppressed.
"""

from __future__ import annotations

import hashlib
import re
import uuid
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

# Bounded item-id catalog. PostHog surveys use UUIDs and experiments use
# numeric ids; the shipped in-app survey/experiment subjects are explicit too.
IN_APP_SURVEY_IDS: frozenset[str] = frozenset({"latexy-product-feedback"})
IN_APP_EXPERIMENT_IDS: frozenset[str] = frozenset()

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
_SURVEY_FIXTURE_RE = re.compile(r"^survey-\d{1,12}$")
_EXPERIMENT_FIXTURE_RE = re.compile(r"^exp-\d{1,12}$")
_NUMERIC_EXPERIMENT_RE = re.compile(r"^[1-9][0-9]{0,19}$")
_SUBJECT_KEY_RE = re.compile(r"^[0-9a-f]{32,64}$")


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


def _is_uuid(raw: str) -> bool:
    try:
        parsed = uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        return False
    return str(parsed) == raw.lower()


def item_id_in_catalog(item_type: str, item_id: str) -> bool:
    """Return True only for a bounded known survey/experiment subject id."""

    if item_type == "survey":
        return (
            item_id in IN_APP_SURVEY_IDS
            or _is_uuid(item_id)
            or _SURVEY_FIXTURE_RE.fullmatch(item_id) is not None
        )
    if item_type == "experiment":
        return (
            item_id in IN_APP_EXPERIMENT_IDS
            or _NUMERIC_EXPERIMENT_RE.fullmatch(item_id) is not None
            or _EXPERIMENT_FIXTURE_RE.fullmatch(item_id) is not None
            or _is_uuid(item_id)
        )
    return False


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


def pseudonymous_subject_key(user_id: Any) -> str:
    """One-way pseudonymous subject key used for distinct-user counting."""

    return hashlib.sha256(
        f"latexy-posthog-controls-subject:{user_id}".encode("utf-8")
    ).hexdigest()[:32]


def _pseudonymous_or_fallback(user_id: Any, metadata: Mapping[str, Any]) -> str:
    stored = metadata.get("subject_key")
    if isinstance(stored, str) and _SUBJECT_KEY_RE.fullmatch(stored):
        return stored
    return pseudonymous_subject_key(user_id)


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
    if not item_id_in_catalog(normalized_type, normalized_id):
        raise SurveyExperimentEventError(
            "item_id is not a registered survey or experiment identifier"
        )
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
        "subject_key": pseudonymous_subject_key(user_id),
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


def _complementary_suppressed_rows(
    groups: Mapping[str, Mapping[str, set[str]]],
) -> dict[str, dict[str, int | None]]:
    """Suppress 1-4 cells and enough visible cells to defeat subtraction."""

    visible: dict[str, dict[str, int | None]] = {
        group: {event: None for event in EVENT_TYPES} for group in groups
    }
    for event in EVENT_TYPES:
        raw = {
            group: len(event_sets.get(event, set()))
            for group, event_sets in groups.items()
        }
        hidden = {
            group for group, count in raw.items() if 0 < count < MIN_SAMPLE
        }
        if hidden:
            hidden_total = sum(raw[group] for group in hidden)
            candidates = sorted(
                (count, group)
                for group, count in raw.items()
                if group not in hidden and count >= MIN_SAMPLE
            )
            for count, group in candidates:
                if hidden_total >= MIN_SAMPLE:
                    break
                hidden.add(group)
                hidden_total += count
        for group, count in raw.items():
            if group in hidden:
                visible[group][event] = None
            else:
                value, _ = _suppressed_count(count)
                visible[group][event] = value
    return visible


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
    if normalized_id is not None:
        if normalized_type is not None:
            if not item_id_in_catalog(normalized_type, normalized_id):
                raise SurveyExperimentEventError(
                    "item_id is not a registered survey or experiment identifier"
                )
        elif not (
            item_id_in_catalog("survey", normalized_id)
            or item_id_in_catalog("experiment", normalized_id)
        ):
            raise SurveyExperimentEventError(
                "item_id is not a registered survey or experiment identifier"
            )
    current = now or _now()
    if current.tzinfo is None or current.utcoffset() is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    start = current - timedelta(days=days)

    raw_rows = (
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
            .order_by(UsageAnalytics.created_at.desc(), UsageAnalytics.id.desc())
            .limit(MAX_EVENT_ROWS + 1)
        )
    ).all()
    rows_truncated = len(raw_rows) > MAX_EVENT_ROWS
    rows = raw_rows[:MAX_EVENT_ROWS]

    # item_key -> event -> set[pseudonymous subject]
    subjects: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(
        lambda: {event: set() for event in EVENT_TYPES}
    )
    plans: dict[tuple[str, str], dict[str, dict[str, set[str]]]] = defaultdict(
        lambda: defaultdict(lambda: {event: set() for event in EVENT_TYPES})
    )
    features: dict[tuple[str, str], dict[str, dict[str, set[str]]]] = defaultdict(
        lambda: defaultdict(lambda: {event: set() for event in EVENT_TYPES})
    )
    scores: dict[tuple[str, str], dict[str, tuple[datetime, int]]] = defaultdict(dict)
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
        if not item_id_in_catalog(derived_type, raw_item_id):
            continue
        if normalized_id and raw_item_id != normalized_id:
            continue
        item_key = (derived_type, raw_item_id)
        subject = _pseudonymous_or_fallback(user_id, metadata)
        subjects[item_key][derived_event].add(subject)
        plan = _bounded_plan(metadata.get("plan_family"))
        plans[item_key][plan][derived_event].add(subject)
        raw_feature = metadata.get("feature_key")
        if isinstance(raw_feature, str) and is_allowed_feature_label(raw_feature):
            features[item_key][raw_feature][derived_event].add(subject)
        when = _coerce_aware(created_at)
        if derived_type == "survey" and derived_event == "completion":
            raw_score = metadata.get("score")
            if (
                isinstance(raw_score, int)
                and not isinstance(raw_score, bool)
                and 0 <= raw_score <= 10
            ):
                existing = scores[item_key].get(subject)
                if when is not None and (existing is None or when >= existing[0]):
                    scores[item_key][subject] = (when, raw_score)
                elif existing is None:
                    scores[item_key][subject] = (datetime.min.replace(tzinfo=timezone.utc), raw_score)
        if when is not None:
            previous = last_seen.get(item_key)
            if previous is None or when > previous:
                last_seen[item_key] = when

    items: list[dict[str, Any]] = []
    suppressed_items = 0
    sorted_keys = sorted(subjects)
    items_truncated = len(sorted_keys) > MAX_REPORT_ITEMS
    for item_key in sorted_keys[:MAX_REPORT_ITEMS]:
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

        plan_visible = _complementary_suppressed_rows(plans[item_key])
        plan_rows: list[dict[str, Any]] = []
        for plan in sorted(plan_visible):
            event_sets = plans[item_key][plan]
            row_suppressed = any(
                plan_visible[plan][event] is None
                for event in EVENT_TYPES
                if len(event_sets.get(event, set())) > 0
            )
            any_suppressed = any_suppressed or row_suppressed
            plan_rows.append(
                {
                    "plan_family": plan,
                    "exposure": plan_visible[plan]["exposure"],
                    "completion": plan_visible[plan]["completion"],
                    "dismissal": plan_visible[plan]["dismissal"],
                    "raw_present": bool(
                        len(event_sets["exposure"]) + len(event_sets["completion"]) > 0
                    ),
                    "suppressed": row_suppressed,
                }
            )

        feature_visible = _complementary_suppressed_rows(features[item_key])
        feature_rows: list[dict[str, Any]] = []
        for feature in sorted(feature_visible):
            event_sets = features[item_key][feature]
            row_suppressed = any(
                feature_visible[feature][event] is None
                for event in EVENT_TYPES
                if len(event_sets.get(event, set())) > 0
            )
            any_suppressed = any_suppressed or row_suppressed
            feature_rows.append(
                {
                    "feature_key": feature,
                    "exposure": feature_visible[feature]["exposure"],
                    "completion": feature_visible[feature]["completion"],
                    "dismissal": feature_visible[feature]["dismissal"],
                    "suppressed": row_suppressed,
                }
            )

        score_map = scores.get(item_key, {})
        score_values = [score for _, score in score_map.values()]
        score_avg: float | None = None
        if len(score_values) >= MIN_SAMPLE:
            score_avg = round(sum(score_values) / len(score_values), 2)
        score_suppressed = bool(score_values) and score_avg is None
        if score_suppressed:
            any_suppressed = True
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
                "scores_suppressed": score_suppressed,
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
        "items_truncated": items_truncated,
        "rows_truncated": rows_truncated,
        "window_capped": rows_truncated,
        "latest_window_capped": rows_truncated,
        "max_event_rows": MAX_EVENT_ROWS,
        "truncated": items_truncated or rows_truncated,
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
    "item_id_in_catalog",
    "pseudonymous_subject_key",
    "record_event",
    "sample_report",
)
