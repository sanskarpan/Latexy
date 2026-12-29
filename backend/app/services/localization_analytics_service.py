"""Privacy-safe localization usage and error coverage analytics (issue #2150).

Data boundary
-------------
Localization telemetry reuses the existing ``usage_analytics`` JSONB column and
stores no translated text, interpolation values, message text, free-form client
metadata, account identifier, IP address, or user-agent string. A localization
event row contains only:

* the canonical action (``locale_switch``, ``missing_key``, ``fallback_en``);
* a bounded ``ui_locale`` enum from the supported UI chrome locales;
* an optional bounded known message key (or ``unknown``);
* an optional bounded reason enum;
* an optional bounded ``from_locale`` enum for switches; and
* an opaque retry ``event_id`` when the client supplied one.

The capture route optionally resolves the signed-in account only to classify
internal/test traffic on the stored row (``is_test_event``) so switch counts and
error coverage follow the same cohort exclusion as page/feature events. The
account identifier is never written to a localization event row.

Page views and feature-usage rows already persist their bounded metadata; this
report reads only their ``ui_locale`` field to compute active users and event
totals by locale. Rows with a non-enum locale are ignored rather than grouped.
Rows with neither a user identifier nor a device fingerprint are not counted as
active users, so identity-less repeats cannot inflate the active-user cohort or
defeat suppression.

Consent
-------
Ingestion requires the latest first-party consent decision for the opaque
browser identifier to be ``granted``. A later denial or withdrawal supersedes
the earlier grant immediately. The browser client checks the same shared
analytics consent gate before sending anything, so no event is generated while
consent is absent, denied or withdrawn.

Suppression and guardrails
--------------------------
The report is aggregate-only. Locale is the explicit UI language choice; no
language is inferred from content, name, email, location, or document language.
Any count of 1-4 is replaced with ``null`` and named in ``suppressed_cells``.
A locale cohort of 1-4 active users hides that locale's counts and drops its
error/switch breakdown rows. Complementary suppression hides a parent total
whenever a child row is hidden, preventing subtraction from visible siblings.
Switch intensity is reported as ``switches_per_100_active_users`` (events per
100 active users, not a percentage of users) and is withheld whenever the
denominator or switch event count is below five.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import models
from .analytics_definitions import cohort_context, exclude_internal_event
from .consent_analytics_service import CONSENT_ACTIONS, DECISION_BY_ACTION

UsageAnalytics = models.UsageAnalytics

UI_LOCALES: tuple[str, ...] = ("en", "hi", "mr", "te", "pa", "bn")
UI_LOCALE_LABELS: dict[str, str] = {
    "en": "English",
    "hi": "Hindi",
    "mr": "Marathi",
    "te": "Telugu",
    "pa": "Punjabi",
    "bn": "Bengali",
}

LOCALE_SWITCH = "locale_switch"
MISSING_KEY = "missing_key"
FALLBACK_EN = "fallback_en"
LOCALIZATION_ACTIONS: tuple[str, ...] = (
    LOCALE_SWITCH,
    MISSING_KEY,
    FALLBACK_EN,
)
LOCALIZATION_RESOURCE_TYPE = "localization"

PAGE_VIEW_ACTION = "page_view"
FEATURE_USAGE_ACTION = "feature_usage"
LOCALE_USAGE_ACTIONS: tuple[str, ...] = (PAGE_VIEW_ACTION, FEATURE_USAGE_ACTION)
TRACKED_ACTIONS: tuple[str, ...] = (
    PAGE_VIEW_ACTION,
    FEATURE_USAGE_ACTION,
    *LOCALIZATION_ACTIONS,
)

UNKNOWN_MESSAGE_KEY = "unknown"
# Mirrors frontend/src/lib/ui-message-keys.ts. Keep this explicit allowlist so a
# client cannot persist an unbounded or free-form label.
MESSAGE_KEYS: frozenset[str] = frozenset(
    {
        "a11y.skipToContent",
        "nav.platform",
        "nav.templates",
        "nav.pricing",
        "nav.resources",
        "nav.faq",
        "nav.dashboard",
        "nav.workspace",
        "nav.tracker",
        "nav.studio",
        "nav.billing",
        "nav.developerApi",
        "nav.aiProviders",
        "nav.settings",
        "nav.admin",
        "nav.privacy",
        "nav.terms",
        "nav.account",
        "nav.closeAccountMenu",
        "nav.openAccountMenu",
        "nav.closeNavigationMenu",
        "nav.openNavigationMenu",
        "nav.menu",
        "nav.close",
        "nav.logIn",
        "nav.tryFree",
        "nav.signOut",
        "nav.signingOut",
        "nav.install",
        "nav.installLatexy",
        "locale.label",
        "locale.uiLanguage",
        "locale.documentLanguageHint",
        "auth.welcomeBack",
        "auth.signInContinue",
        "auth.noAccount",
        "auth.createAccount",
        "auth.setResumeRight",
        "auth.alreadyAccount",
        "auth.signUp",
        "auth.signIn",
        "auth.email",
        "auth.fullName",
        "auth.password",
        "auth.confirmPassword",
        "auth.forgotPassword",
        "auth.atLeastEight",
        "auth.passwordMismatch",
        "auth.orEmail",
        "auth.orSignUpEmail",
        "auth.redirecting",
        "auth.passkey",
        "auth.waitingPasskey",
        "auth.passkeyHint",
        "auth.signInRequired",
        "auth.signInRequiredDescription",
        "auth.continueToLogin",
        "workspace.label",
        "workspace.resumeLibrary",
        "workspace.description",
        "workspace.newResume",
        "workspace.searchContent",
        "workspace.runHistory",
        "workspace.matchToJob",
        "workspace.export",
        "workspace.noResumes",
        "workspace.noSearchResults",
        "workspace.createFirst",
        "workspace.createResume",
        "workspace.today",
        "workspace.updatedDays",
        "workspace.updatedDays_plural",
        "workspace.resumeCount",
        "workspace.resumeCount_plural",
        "workspace.documentLanguage",
        "workspace.documentLanguageDescription",
        "onboarding.gettingStarted",
        "onboarding.skip",
        "onboarding.back",
        "onboarding.next",
        "onboarding.welcomeTitle",
        "onboarding.welcomeDescription",
        "onboarding.workflowTitle",
        "onboarding.workflowDescription",
        "onboarding.createFirst",
        "onboarding.skipExplore",
    }
)
ALLOWED_MESSAGE_KEYS: frozenset[str] = MESSAGE_KEYS | {UNKNOWN_MESSAGE_KEY}

LOCALIZATION_REASONS: frozenset[str] = frozenset(
    {
        "user_selected",
        "missing_override",
        "unknown_key",
        "unknown",
    }
)
DEFAULT_REASON = "unknown"

MIN_COHORT_SIZE = 5
MAX_RANGE_DAYS = 366
MAX_EVENT_ROWS = 200_000
# Retry dedupe is bounded to a recent window so the JSONB lookup can use the
# indexed created_at column instead of scanning all historical metadata.
EVENT_ID_DEDUPE_WINDOW = timedelta(days=30)
SWITCH_METRIC = "switches_per_100_active_users"
_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class ConsentRequiredError(ValueError):
    """Raised when no current first-party analytics grant covers the visitor."""


def normalize_ui_locale(value: Any) -> str | None:
    """Return a canonical UI locale enum value, or None for anything else."""

    if not isinstance(value, str):
        return None
    raw = value.strip()
    return raw if raw in UI_LOCALES else None


def normalize_identifier(value: Any) -> str | None:
    """Keep an opaque client identifier only when it is a bounded safe token."""

    if value is None:
        return None
    raw = str(value).strip()
    if not raw or _IDENTIFIER_PATTERN.fullmatch(raw) is None:
        return None
    return raw


def normalize_message_key(value: Any) -> str:
    """Validate a known UI message key (or the literal ``unknown``)."""

    if not isinstance(value, str):
        raise ValueError("message_key must be a known UI message key or 'unknown'")
    candidate = value.strip()
    if candidate not in ALLOWED_MESSAGE_KEYS:
        raise ValueError("message_key must be a known UI message key or 'unknown'")
    return candidate


def normalize_reason(value: Any, action: str) -> str:
    if value is None:
        if action == LOCALE_SWITCH:
            return "user_selected"
        if action == FALLBACK_EN:
            return "missing_override"
        if action == MISSING_KEY:
            return "unknown_key"
        return DEFAULT_REASON
    if not isinstance(value, str):
        raise ValueError("reason must be a bounded localization reason")
    candidate = value.strip().lower()
    if candidate not in LOCALIZATION_REASONS:
        raise ValueError("reason must be a bounded localization reason")
    return candidate


def stored_message_key(value: Any) -> str:
    """Bound a stored metadata value for reporting; never echo free text."""

    if isinstance(value, str) and value.strip() in ALLOWED_MESSAGE_KEYS:
        return value.strip()
    return UNKNOWN_MESSAGE_KEY


def stored_reason(value: Any) -> str:
    if isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in LOCALIZATION_REASONS:
            return candidate
    return DEFAULT_REASON


async def _latest_consent_decision(db: AsyncSession, anonymous_id: str) -> str | None:
    """Latest first-party consent choice for this opaque browser id."""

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


def _resolve_period(
    *,
    days: int,
    start_date: date | None,
    end_date: date | None,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Return UTC ``[start, end)`` bounds for a relative or explicit range."""

    current = now or datetime.now(timezone.utc)
    if start_date is None and end_date is None:
        from .analytics_definitions import utc_day_window

        _start_day, _end_day, start_at, end_at, _period_days = utc_day_window(
            days, now=current
        )
        return start_at, end_at
    if end_date is not None:
        if end_date >= date.max:
            raise ValueError("end_date must be on or before 9999-12-30")
        try:
            next_day = end_date + timedelta(days=1)
        except OverflowError as exc:
            raise ValueError("end_date is outside the supported range") from exc
        end_at = datetime.combine(next_day, time.min, tzinfo=timezone.utc)
    else:
        end_at = current
    if start_date is not None:
        start_at = datetime.combine(start_date, time.min, tzinfo=timezone.utc)
    else:
        try:
            start_at = end_at - timedelta(days=max(1, min(int(days), MAX_RANGE_DAYS)))
        except OverflowError as exc:
            raise ValueError("start_date is outside the supported range") from exc
    if start_at >= end_at:
        raise ValueError("start_date must be before end_date")
    if end_at - start_at > timedelta(days=MAX_RANGE_DAYS):
        raise ValueError("date range cannot exceed 366 days")
    return start_at, end_at


def _identity_key(user_id: Any, device_fingerprint: Any) -> str | None:
    """Return the distinct-visitor key, or None when the row is identity-less.

    A row id is never used as a fallback identity: otherwise one anonymous
    visitor without a fingerprint would be counted as one active user per event.
    """

    if user_id:
        return f"u:{user_id}"
    if device_fingerprint:
        return f"d:{device_fingerprint}"
    return None


def _suppress_count(value: int) -> tuple[int | None, bool]:
    if 0 < value < MIN_COHORT_SIZE:
        return None, True
    return value, False


def _empty_locale_stats() -> dict[str, Any]:
    return {
        "active_users": set(),
        "page_views": 0,
        "feature_events": 0,
        "locale_switches": 0,
        "missing_keys": 0,
        "fallback_en": 0,
    }


def _locale_row(locale: str, stats: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    raw_counts = {
        "active_users": len(stats["active_users"]),
        "page_views": int(stats["page_views"]),
        "feature_events": int(stats["feature_events"]),
        "locale_switches": int(stats["locale_switches"]),
        "missing_keys": int(stats["missing_keys"]),
        "fallback_en": int(stats["fallback_en"]),
    }
    row: dict[str, Any] = {
        "locale": locale,
        "ui_locale": locale,
        "label": UI_LOCALE_LABELS.get(locale, locale),
    }
    suppressed_cells: list[str] = []
    active = raw_counts["active_users"]

    if 0 < active < MIN_COHORT_SIZE:
        # A small active-user cohort hides every count in the locale bucket so
        # no other metric can be used to recover the cohort size.
        for field in raw_counts:
            row[field] = None
            suppressed_cells.append(field)
        row["events"] = None
        suppressed_cells.append("events")
    else:
        for field, value in raw_counts.items():
            visible, suppressed = _suppress_count(value)
            row[field] = visible
            if suppressed:
                suppressed_cells.append(field)
        if suppressed_cells:
            row["events"] = None
            suppressed_cells.append("events")
        else:
            row["events"] = (
                raw_counts["page_views"]
                + raw_counts["feature_events"]
                + raw_counts["locale_switches"]
                + raw_counts["missing_keys"]
                + raw_counts["fallback_en"]
            )

    switches = raw_counts["locale_switches"]
    if (
        active >= MIN_COHORT_SIZE
        and not (0 < switches < MIN_COHORT_SIZE)
        and row["locale_switches"] is not None
    ):
        # Switches per 100 active users, deliberately not a percentage of users:
        # a visitor can switch more than once, so the value may exceed 100.
        row[SWITCH_METRIC] = round((switches / active) * 100, 2)
    else:
        row[SWITCH_METRIC] = None
        if (
            (0 < active < MIN_COHORT_SIZE)
            or (0 < switches < MIN_COHORT_SIZE)
            or (active < MIN_COHORT_SIZE and switches > 0)
        ):
            suppressed_cells.append(SWITCH_METRIC)

    row["missing_key"] = row.get("missing_keys")
    row["switches"] = row.get("locale_switches")
    row["suppressed_cells"] = sorted(set(suppressed_cells))
    row["suppressed"] = bool(row["suppressed_cells"])
    return row, row["suppressed"]


def _error_counts_row(
    base: Mapping[str, Any],
    counts: Mapping[str, int],
    *,
    hide_missing_key: bool = False,
    hide_fallback_en: bool = False,
) -> dict[str, Any]:
    row = dict(base)
    suppressed_cells: list[str] = []
    raw_missing = int(counts.get(MISSING_KEY, 0))
    raw_fallback = int(counts.get(FALLBACK_EN, 0))
    raw_total = raw_missing + raw_fallback
    forced_fields = {
        MISSING_KEY: hide_missing_key,
        FALLBACK_EN: hide_fallback_en,
    }
    raw_fields = {
        MISSING_KEY: raw_missing,
        FALLBACK_EN: raw_fallback,
    }
    for field in (MISSING_KEY, FALLBACK_EN):
        raw_value = raw_fields[field]
        if forced_fields[field] and raw_value > 0:
            row[field] = None
            suppressed_cells.append(field)
            continue
        visible, suppressed = _suppress_count(raw_value)
        row[field] = visible
        if suppressed:
            suppressed_cells.append(field)
    if suppressed_cells or 0 < raw_total < MIN_COHORT_SIZE:
        row["total"] = None
        if raw_total > 0:
            suppressed_cells.append("total")
    else:
        row["total"] = raw_total
    row["suppressed_cells"] = sorted(set(suppressed_cells))
    row["suppressed"] = bool(row["suppressed_cells"])
    return row


class LocalizationAnalyticsService:
    """Record consent-gated localization events and publish aggregate reports."""

    async def record_event(
        self,
        db: AsyncSession,
        *,
        action: str,
        ui_locale: Any,
        message_key: Any = None,
        reason: Any = None,
        from_locale: Any = None,
        event_id: Any = None,
        anonymous_id: Any,
        user_id: Any = None,
    ) -> dict[str, Any]:
        """Persist one bounded localization event.

        ``user_id`` is optional and used only to classify internal/test traffic
        on the stored row via ``users.is_test_account``; the identifier itself
        is never persisted on the localization row.

        ``event_id`` retry deduplication is checked within
        ``EVENT_ID_DEDUPE_WINDOW`` so the JSONB lookup stays bounded by the
        indexed ``created_at`` column instead of scanning all history; an
        advisory transaction lock still serializes concurrent retries.
        """
        canonical_action = str(action or "").strip().lower()
        if canonical_action not in LOCALIZATION_ACTIONS:
            raise ValueError(
                "action must be locale_switch, missing_key or fallback_en"
            )
        canonical_locale = normalize_ui_locale(ui_locale)
        if canonical_locale is None:
            raise ValueError(
                f"ui_locale must be one of: {', '.join(UI_LOCALES)}"
            )

        canonical_from: str | None = None
        if from_locale is not None:
            canonical_from = normalize_ui_locale(from_locale)
            if canonical_from is None:
                raise ValueError(
                    f"from_locale must be one of: {', '.join(UI_LOCALES)}"
                )

        canonical_message_key: str | None = None
        if message_key is not None:
            canonical_message_key = normalize_message_key(message_key)
        if canonical_action in (MISSING_KEY, FALLBACK_EN):
            canonical_message_key = canonical_message_key or UNKNOWN_MESSAGE_KEY
        else:
            canonical_message_key = None

        canonical_reason = normalize_reason(reason, canonical_action)
        canonical_anonymous_id = normalize_identifier(anonymous_id)
        if canonical_anonymous_id is None:
            raise ValueError("anonymous_id must be a bounded opaque identifier")
        canonical_event_id: str | None = None
        if event_id is not None:
            canonical_event_id = normalize_identifier(event_id)
            if canonical_event_id is None:
                raise ValueError("event_id must be a bounded opaque identifier")

        decision = await _latest_consent_decision(db, canonical_anonymous_id)
        if decision != "granted":
            raise ConsentRequiredError("analytics consent is required")

        if canonical_event_id is not None:
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"localization-event:{canonical_event_id}"},
            )
            # Bound the unindexed JSONB event_id lookup to a recent window so it
            # can use the created_at index instead of scanning all history. The
            # advisory lock above still serializes concurrent retries for the
            # same event_id inside the window.
            dedupe_cutoff = datetime.now(timezone.utc) - EVENT_ID_DEDUPE_WINDOW
            existing = (
                await db.execute(
                    select(UsageAnalytics.id)
                    .where(
                        UsageAnalytics.action.in_(LOCALIZATION_ACTIONS),
                        UsageAnalytics.resource_type == LOCALIZATION_RESOURCE_TYPE,
                        UsageAnalytics.created_at >= dedupe_cutoff,
                        UsageAnalytics.event_metadata["event_id"].as_string()
                        == canonical_event_id,
                    )
                    .order_by(
                        UsageAnalytics.created_at.desc(), UsageAnalytics.id.desc()
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if existing is not None:
                return {
                    "accepted": True,
                    "recorded": False,
                    "duplicate": True,
                    "action": canonical_action,
                    "ui_locale": canonical_locale,
                }

        metadata: dict[str, Any] = {
            "ui_locale": canonical_locale,
            "reason": canonical_reason,
        }
        if canonical_action == LOCALE_SWITCH and canonical_from is not None:
            metadata["from_locale"] = canonical_from
        if canonical_message_key is not None:
            metadata["message_key"] = canonical_message_key
        if canonical_event_id is not None:
            metadata["event_id"] = canonical_event_id

        is_test_event = False
        if user_id:
            test_row = await db.execute(
                select(models.User.is_test_account)
                .where(models.User.id == user_id)
                .limit(1)
            )
            is_test_event = test_row.scalar_one_or_none() is True

        db.add(
            UsageAnalytics(
                user_id=None,
                device_fingerprint=None,
                action=canonical_action,
                resource_type=LOCALIZATION_RESOURCE_TYPE,
                event_metadata=metadata,
                ip_address=None,
                user_agent=None,
                is_test_event=is_test_event,
            )
        )
        await db.commit()
        return {
            "accepted": True,
            "recorded": True,
            "duplicate": False,
            "action": canonical_action,
            "ui_locale": canonical_locale,
        }

    async def snapshot(
        self,
        db: AsyncSession,
        *,
        days: int = 30,
        start_date: date | None = None,
        end_date: date | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        start_at, end_at = _resolve_period(
            days=days,
            start_date=start_date,
            end_date=end_date,
        )
        internal_event_filter = exclude_internal_event(
            include_internal=include_internal
        )

        rows = (
            await db.execute(
                select(
                    UsageAnalytics.user_id,
                    UsageAnalytics.device_fingerprint,
                    UsageAnalytics.action,
                    UsageAnalytics.event_metadata,
                    UsageAnalytics.created_at,
                )
                .where(
                    UsageAnalytics.action.in_(TRACKED_ACTIONS),
                    UsageAnalytics.created_at >= start_at,
                    UsageAnalytics.created_at < end_at,
                    *(
                        []
                        if internal_event_filter is None
                        else [internal_event_filter]
                    ),
                )
                # Keep the newest rows when the scan limit is reached instead of
                # silently dropping the most recent activity in a busy window.
                .order_by(UsageAnalytics.created_at.desc(), UsageAnalytics.id.desc())
                .limit(MAX_EVENT_ROWS + 1)
            )
        ).all()
        truncated_events = len(rows) > MAX_EVENT_ROWS
        rows = rows[:MAX_EVENT_ROWS]

        locale_stats: dict[str, dict[str, Any]] = {
            locale: _empty_locale_stats() for locale in UI_LOCALES
        }
        global_active_users: set[str] = set()
        error_buckets: dict[tuple[str, str, str], dict[str, int]] = defaultdict(
            lambda: {MISSING_KEY: 0, FALLBACK_EN: 0}
        )

        for user_id, device_fingerprint, action, metadata, created_at in rows:
            if action not in TRACKED_ACTIONS or created_at is None:
                continue
            safe_metadata = metadata if isinstance(metadata, Mapping) else {}
            locale = normalize_ui_locale(safe_metadata.get("ui_locale"))
            if locale is None:
                # Non-enum locales are ignored rather than grouped or echoed.
                continue
            stats = locale_stats[locale]

            if action == PAGE_VIEW_ACTION:
                stats["page_views"] += 1
                identity = _identity_key(user_id, device_fingerprint)
                if identity is not None:
                    stats["active_users"].add(identity)
                    global_active_users.add(identity)
            elif action == FEATURE_USAGE_ACTION:
                stats["feature_events"] += 1
                identity = _identity_key(user_id, device_fingerprint)
                if identity is not None:
                    stats["active_users"].add(identity)
                    global_active_users.add(identity)
            elif action == LOCALE_SWITCH:
                stats["locale_switches"] += 1
            elif action in (MISSING_KEY, FALLBACK_EN):
                key = stored_message_key(safe_metadata.get("message_key"))
                reason = stored_reason(safe_metadata.get("reason"))
                stats_key = "missing_keys" if action == MISSING_KEY else FALLBACK_EN
                stats[stats_key] += 1
                error_buckets[(locale, key, reason)][action] += 1

        locale_rows_by_locale: dict[str, dict[str, Any]] = {}
        locale_hidden_cohort: dict[str, bool] = {}
        for locale in UI_LOCALES:
            row, _hidden = _locale_row(locale, locale_stats[locale])
            locale_rows_by_locale[locale] = row
            locale_hidden_cohort[locale] = (
                0 < len(locale_stats[locale]["active_users"]) < MIN_COHORT_SIZE
            )

        message_error_rows: list[dict[str, Any]] = []
        message_errors_by_gap: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        dropped_error_rows = 0
        for (locale, key, reason), counts in error_buckets.items():
            # Error breakdowns for a hidden locale cohort are dropped entirely so
            # they cannot expose activity for a cohort whose locale row is hidden.
            if locale_hidden_cohort.get(locale, False):
                dropped_error_rows += 1
                continue
            row = _error_counts_row(
                {
                    "locale": locale,
                    "ui_locale": locale,
                    "label": UI_LOCALE_LABELS.get(locale, locale),
                    "message_key": key,
                    "reason": reason,
                },
                counts,
            )
            message_error_rows.append(row)
            message_errors_by_gap[(locale, key)].append(row)
        message_error_rows.sort(
            key=lambda item: (
                -(
                    (item["total"] or 0)
                    if item["total"] is not None
                    else 0
                ),
                UI_LOCALES.index(item["locale"])
                if item["locale"] in UI_LOCALES
                else len(UI_LOCALES),
                item["message_key"],
                item["reason"],
            )
        )

        gap_buckets: dict[tuple[str, str], dict[str, int]] = defaultdict(
            lambda: {MISSING_KEY: 0, FALLBACK_EN: 0}
        )
        for (locale, key, _reason), counts in error_buckets.items():
            gap_buckets[(locale, key)][MISSING_KEY] += int(counts[MISSING_KEY])
            gap_buckets[(locale, key)][FALLBACK_EN] += int(counts[FALLBACK_EN])

        coverage_gaps: list[dict[str, Any]] = []
        gaps_by_locale: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for (locale, key), counts in gap_buckets.items():
            if locale_hidden_cohort.get(locale, False):
                continue
            children = message_errors_by_gap.get((locale, key), [])
            row = _error_counts_row(
                {
                    "locale": locale,
                    "ui_locale": locale,
                    "label": UI_LOCALE_LABELS.get(locale, locale),
                    "message_key": key,
                },
                counts,
                hide_missing_key=any(
                    "missing_key" in child["suppressed_cells"] for child in children
                ),
                hide_fallback_en=any(
                    "fallback_en" in child["suppressed_cells"] for child in children
                ),
            )
            if any(child["suppressed_cells"] for child in children):
                # Complementary suppression: hide the parent total whenever any
                # child row is hidden so subtraction cannot recover that child.
                row["total"] = None
                row["suppressed_cells"] = sorted(
                    {*row["suppressed_cells"], "total"}
                )
                row["suppressed"] = True
            coverage_gaps.append(row)
            gaps_by_locale[locale].append(row)
        coverage_gaps.sort(
            key=lambda item: (
                -(
                    (item["total"] or 0)
                    if item["total"] is not None
                    else 0
                ),
                UI_LOCALES.index(item["locale"])
                if item["locale"] in UI_LOCALES
                else len(UI_LOCALES),
                item["message_key"],
            )
        )

        # Complementary suppression across the locale totals: if any gap child
        # hides a component, hide the same component in the parent locale row.
        for locale, row in locale_rows_by_locale.items():
            if locale_hidden_cohort.get(locale, False):
                continue
            gaps = gaps_by_locale.get(locale, [])
            hide_missing = any(
                "missing_key" in gap["suppressed_cells"] for gap in gaps
            )
            hide_fallback = any(
                "fallback_en" in gap["suppressed_cells"] for gap in gaps
            )
            extra_suppressed: set[str] = set()
            if hide_missing:
                row["missing_keys"] = None
                extra_suppressed.add("missing_keys")
            if hide_fallback:
                row["fallback_en"] = None
                extra_suppressed.add("fallback_en")
            if extra_suppressed:
                row["events"] = None
                extra_suppressed.add("events")
                row["suppressed_cells"] = sorted(
                    {*row["suppressed_cells"], *extra_suppressed}
                )
            row["missing_key"] = row["missing_keys"]
            row["switches"] = row["locale_switches"]
            row["suppressed"] = bool(row["suppressed_cells"])

        locale_rows = list(locale_rows_by_locale.values())
        locale_rows.sort(
            key=lambda item: (
                -(item["active_users"] if item["active_users"] is not None else 0),
                UI_LOCALES.index(item["locale"]),
            )
        )

        suppressed_rows = dropped_error_rows
        suppressed_cells = 0
        suppressed_fields: set[str] = set()
        for row in locale_rows:
            if row["suppressed"]:
                suppressed_rows += 1
            suppressed_cells += len(row["suppressed_cells"])
            suppressed_fields.update(row["suppressed_cells"])
        for row in message_error_rows:
            if row["suppressed"]:
                suppressed_rows += 1
            suppressed_cells += len(row["suppressed_cells"])
            suppressed_fields.update(row["suppressed_cells"])
        for row in coverage_gaps:
            if row["suppressed"]:
                suppressed_rows += 1
            suppressed_cells += len(row["suppressed_cells"])
            suppressed_fields.update(row["suppressed_cells"])

        raw_summary = {
            "active_users": len(global_active_users),
            "page_views": sum(int(s["page_views"]) for s in locale_stats.values()),
            "feature_events": sum(int(s["feature_events"]) for s in locale_stats.values()),
            "locale_switches": sum(
                int(s["locale_switches"]) for s in locale_stats.values()
            ),
            "missing_keys": sum(int(s["missing_keys"]) for s in locale_stats.values()),
            "fallback_en": sum(int(s["fallback_en"]) for s in locale_stats.values()),
        }
        summary: dict[str, Any] = {}
        summary_suppressed: list[str] = []
        for field, value in raw_summary.items():
            visible, suppressed = _suppress_count(value)
            if field in suppressed_fields and value > 0:
                visible = None
                suppressed = True
            summary[field] = visible
            if suppressed:
                summary_suppressed.append(field)
        summary["suppressed_cells"] = sorted(set(summary_suppressed))
        summary["missing_key"] = summary["missing_keys"]
        if summary_suppressed:
            suppressed_rows += 1

        switch_rate_rows: list[dict[str, Any]] = []
        for row in locale_rows:
            rate_fields = [
                field
                for field in (
                    "active_users",
                    "locale_switches",
                    SWITCH_METRIC,
                )
                if field in row["suppressed_cells"]
            ]
            switch_rate_rows.append(
                {
                    "locale": row["locale"],
                    "ui_locale": row["ui_locale"],
                    "label": row["label"],
                    "locale_switches": row["locale_switches"],
                    "active_users": row["active_users"],
                    SWITCH_METRIC: row[SWITCH_METRIC],
                    "suppressed": bool(rate_fields),
                    "suppressed_cells": rate_fields,
                }
            )

        period_days = max(1, (end_at.date() - start_at.date()).days)
        notes = [
            "Locale is the explicit UI language choice only; no language is "
            "inferred from content, name, email, location, or document language.",
            "Only aggregate counts leave this endpoint. No account id, anonymous "
            "id, retry key, translated text, interpolation value, message text, "
            "IP address, user-agent string, or document content is stored or returned.",
            "Ingestion requires a current first-party analytics grant; a denial or "
            "withdrawal stops new localization capture immediately.",
            "Capture optionally resolves the signed-in session only to set the "
            "internal/test event flag (is_test_event); the account id is never "
            "stored on a localization event row.",
            f"Counts of 1-{MIN_COHORT_SIZE - 1} are suppressed; a locale cohort "
            f"below {MIN_COHORT_SIZE} active users hides that locale's counts and "
            f"drops its error/switch breakdown rows. Complementary suppression hides "
            f"a parent total whenever a child row is hidden.",
            "Active users are distinct signed-in accounts or anonymous device "
            "identifiers; rows with neither identifier still count as events but are "
            "never counted as active users.",
            "Switch intensity is reported as switches per 100 active users "
            "(`switches_per_100_active_users`): locale_switch events targeting the "
            "locale divided by active users, multiplied by 100. It is not a "
            "percentage of users and can exceed 100 when visitors switch repeatedly; "
            f"it is withheld when either the active-user denominator or switch event "
            f"count is below {MIN_COHORT_SIZE}.",
            f"When more than {MAX_EVENT_ROWS:,} tracked events fall in the period, "
            "the newest rows are kept and older rows are omitted "
            "(truncated_events=true).",
            "Retry-key deduplication is bounded to the most recent "
            f"{EVENT_ID_DEDUPE_WINDOW.days} days so the JSONB lookup can use the "
            "created_at index; concurrent retries are serialized by an advisory lock.",
            "Reconciliation: active users, page views and feature events are read "
            "from first-party page_view/feature_usage rows carrying an allowed "
            "ui_locale enum; locale_switch, missing_key and fallback_en come from "
            "consent-gated localization events. Rows with a non-enum locale are ignored.",
            "UI locale is separate from the document translation language and is "
            "never attached to a user profile for language inference.",
        ]

        return {
            "days": period_days,
            "period": {
                "start": start_at.isoformat(),
                "end": end_at.isoformat(),
                "timezone": "UTC",
            },
            "cohort": await cohort_context(db, include_internal=include_internal),
            "minimum_cohort_size": MIN_COHORT_SIZE,
            "supported_locales": list(UI_LOCALES),
            "locale_labels": dict(UI_LOCALE_LABELS),
            "summary": summary,
            "by_locale": locale_rows,
            "locale_switch_rate": switch_rate_rows,
            "message_errors": message_error_rows,
            "by_message_key": message_error_rows,
            "coverage_gaps": coverage_gaps,
            "suppressed_rows": suppressed_rows,
            "suppressed_cells": suppressed_cells,
            "truncated_events": truncated_events,
            "definitions": {
                "active_users": (
                    "Distinct signed-in account or anonymous device identifier with "
                    "at least one page_view or feature_usage row carrying an allowed "
                    "ui_locale enum in the period. Rows with neither identifier are "
                    "excluded from active users."
                ),
                SWITCH_METRIC: (
                    "locale_switch events targeting the locale divided by active "
                    "users in that locale, multiplied by 100 (switches per 100 active "
                    "users, not a percentage of users); withheld when the active-user "
                    f"denominator or switch event count is below {MIN_COHORT_SIZE}."
                ),
                "missing_key": (
                    "A requested UI message key absent from the catalog; the key "
                    "identifier is bounded to an allowlist or 'unknown'."
                ),
                "fallback_en": (
                    "A known UI message key rendered in English because the locale "
                    "has no explicit translation override."
                ),
                "coverage_gap": (
                    "A locale/message_key pair with at least one missing_key or "
                    "fallback_en event in the period."
                ),
            },
            "notes": notes,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }


localization_analytics_service = LocalizationAnalyticsService()
