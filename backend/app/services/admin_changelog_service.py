"""Admin changelog adoption report: views, unique visitors, click-through.

Aggregate-only and read-only.  Source rows are the consent-gated first-party
``usage_analytics`` events written by ``POST /analytics/track/changelog``:

* ``changelog_viewed`` with metadata ``{"entry_id": <allowlisted slug>}``
* ``changelog_item_clicked`` with the same metadata

Rows never store IP address, user agent, title, release-note text, URL or any
free-form client metadata.  This module returns no user id, device fingerprint,
email or raw event metadata.  Small groups are suppressed: entries with 1-4
distinct viewers, or click-only entries with no viewers, withhold all metrics
(state ``suppressed``); for visible entries click metrics are withheld when
1-4 distinct clickers exist, and feature-adoption values are withheld when
1-4 signed-in viewers adopted.  Entries with no recorded activity stay visible
at zero because they identify nobody.

Feature adoption is a same-window correlation limited to signed-in viewers:
among distinct authenticated viewers of an entry, how many also produced an
allowlisted first-party usage event for the entry's mapped registry feature
key(s) inside the selected date range, divided by distinct authenticated
viewers.  First-party feature usage events only carry the authenticated user
identity, so anonymous viewers are excluded from both the numerator and the
denominator rather than silently undercounting the rate.  Entries with no
mapped feature, or whose feature has no first-party usage event, carry an
explicit status/reason instead of a fabricated zero.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import Text, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..database import models
from .admin_feature_adoption_service import FEATURE_EVENT_ALIASES
from .analytics_definitions import (
    cohort_context,
    exclude_internal_event,
    internal_user_id_subquery,
)
from .changelog_catalog import (
    CHANGELOG_ACTIONS,
    CHANGELOG_CATALOG,
    CHANGELOG_CLICK_ACTION,
    CHANGELOG_ENTRY_IDS,
    CHANGELOG_INSTRUMENTED_FEATURE_KEYS,
    CHANGELOG_VIEW_ACTION,
    FEATURE_STATUS_INSTRUMENTED,
    ChangelogEntryDef,
)

UsageAnalytics = models.UsageAnalytics

MIN_COHORT_SIZE = 5
MAX_RANGE_DAYS = 365

# Map only allowlisted raw feature labels/actions onto the instrumented registry
# keys used by changelog entries.  Arbitrary metadata values stay unmapped.
_FEATURE_KEY_MAP: dict[str, str] = {key: key for key in CHANGELOG_INSTRUMENTED_FEATURE_KEYS}
for _alias, _target in FEATURE_EVENT_ALIASES.items():
    if _target in _FEATURE_KEY_MAP:
        _FEATURE_KEY_MAP.setdefault(_alias, _target)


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
    """Return inclusive UTC day bounds plus the half-open event range."""
    today = datetime.now(timezone.utc).date()
    try:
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
        end_at = datetime.combine(
            end_day + timedelta(days=1), time.min, tzinfo=timezone.utc
        )
    except OverflowError as exc:
        raise ValueError("date range is outside supported calendar bounds") from exc
    return start_day, end_day, start_at, end_at


def _int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _identity(alias: Any):
    """Stable anonymous-or-account visitor identity, never returned."""
    return func.coalesce(
        cast(alias.user_id, Text),
        alias.device_fingerprint,
        cast(alias.id, Text),
    )


def _alias_internal_filter(alias: Any, *, include_internal: bool):
    """Event-level internal/test exclusion for a table alias."""
    if include_internal:
        return None
    return and_(
        alias.is_test_event.is_(False),
        or_(
            alias.user_id.is_(None),
            ~alias.user_id.in_(internal_user_id_subquery()),
        ),
    )


def _pct(part: int, whole: int) -> float:
    return round(part / whole * 100, 2) if whole else 0.0


class AdminChangelogService:
    async def changelog_adoption(
        self,
        db: AsyncSession,
        *,
        days: int = 30,
        start_date: date | str | None = None,
        end_date: date | str | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        days = max(1, min(int(days), MAX_RANGE_DAYS))
        start_day, end_day, start_at, end_at = _resolve_range(
            days=days, start_date=start_date, end_date=end_date
        )
        selected_range_days = (end_day - start_day).days + 1

        entry_expr = UsageAnalytics.event_metadata["entry_id"].as_string()
        identity_expr = _identity(UsageAnalytics)
        base_conditions: list[Any] = [
            UsageAnalytics.created_at >= start_at,
            UsageAnalytics.created_at < end_at,
            UsageAnalytics.action.in_(CHANGELOG_ACTIONS),
        ]
        internal_event_filter = exclude_internal_event(include_internal=include_internal)
        if internal_event_filter is not None:
            base_conditions.append(internal_event_filter)

        aggregate_rows = (
            await db.execute(
                select(
                    entry_expr.label("entry_id"),
                    UsageAnalytics.action.label("action"),
                    func.count(UsageAnalytics.id).label("events"),
                    func.count(func.distinct(identity_expr)).label("identities"),
                    func.max(UsageAnalytics.created_at).label("last_at"),
                )
                .where(*base_conditions, entry_expr.in_(sorted(CHANGELOG_ENTRY_IDS)))
                .group_by(entry_expr, UsageAnalytics.action)
            )
        ).all()

        stats: dict[tuple[str, str], dict[str, Any]] = {}
        for row in aggregate_rows:
            if row.entry_id is None:
                continue
            stats[(str(row.entry_id), str(row.action))] = {
                "events": _int(row.events),
                "identities": _int(row.identities),
                "last_at": row.last_at,
            }

        # Events whose entry_id is missing/outside the catalog are reported only
        # as aggregate counts in reconciliation, never listed or attributed.
        unmatched_conditions: list[Any] = [
            UsageAnalytics.created_at >= start_at,
            UsageAnalytics.created_at < end_at,
            UsageAnalytics.action.in_(CHANGELOG_ACTIONS),
            or_(entry_expr.is_(None), ~entry_expr.in_(sorted(CHANGELOG_ENTRY_IDS))),
        ]
        if internal_event_filter is not None:
            unmatched_conditions.append(internal_event_filter)
        unmatched_rows = (
            await db.execute(
                select(
                    UsageAnalytics.action.label("action"),
                    func.count(UsageAnalytics.id).label("events"),
                )
                .where(*unmatched_conditions)
                .group_by(UsageAnalytics.action)
            )
        ).all()
        unmatched_by_action = {
            str(row.action): _int(row.events) for row in unmatched_rows
        }

        feature_stats: dict[str, dict[str, int]] = {}
        for entry in CHANGELOG_CATALOG:
            if entry.feature_status != FEATURE_STATUS_INSTRUMENTED:
                continue
            feature_stats[entry.entry_id] = await self._feature_adoption_stats(
                db,
                entry=entry,
                start_at=start_at,
                end_at=end_at,
                include_internal=include_internal,
            )

        entries: list[dict[str, Any]] = []
        reported_views = 0
        reported_clicks = 0
        suppressed_entries = 0
        no_activity_entries = 0

        for entry in CHANGELOG_CATALOG:
            view_stat = stats.get((entry.entry_id, CHANGELOG_VIEW_ACTION), {})
            click_stat = stats.get((entry.entry_id, CHANGELOG_CLICK_ACTION), {})
            views = _int(view_stat.get("events", 0))
            clicks = _int(click_stat.get("events", 0))
            unique_visitors = _int(view_stat.get("identities", 0))
            unique_clickers = _int(click_stat.get("identities", 0))
            view_last_at = view_stat.get("last_at")
            click_last_at = click_stat.get("last_at")

            # Suppress the whole entry for a small viewer cohort (1-4) or when
            # clicks exist without any recorded viewers (click-only entry).
            entry_suppressed = (
                0 < unique_visitors < MIN_COHORT_SIZE
                or (unique_visitors == 0 and unique_clickers > 0)
            )
            click_metrics_suppressed = False
            if entry_suppressed:
                suppressed_entries += 1
                state = "suppressed"
                suppression_reason: Optional[str] = "minimum_cohort"
            elif views == 0 and clicks == 0:
                no_activity_entries += 1
                state = "no_activity"
                suppression_reason = None
            else:
                state = "visible"
                suppression_reason = None
                reported_views += views
                # A visible viewer cohort can still have a small clicker group.
                # Withhold click metrics instead of exposing 1-4 clickers.
                click_metrics_suppressed = 0 < unique_clickers < MIN_COHORT_SIZE
                if not click_metrics_suppressed:
                    reported_clicks += clicks

            if entry_suppressed:
                last_event_at = None
            elif click_metrics_suppressed:
                last_event_at = view_last_at
            else:
                last_candidates = [
                    value
                    for value in (view_last_at, click_last_at)
                    if value is not None
                ]
                last_event_at = max(last_candidates) if last_candidates else None

            feature_adoption: dict[str, Any]
            if entry.feature_status != FEATURE_STATUS_INSTRUMENTED:
                feature_adoption = {
                    "status": entry.feature_status,
                    "adopted_visitors": None,
                    "adoption_rate": None,
                    "suppressed": False,
                    "reason": entry.feature_note,
                }
            elif entry_suppressed:
                feature_adoption = {
                    "status": FEATURE_STATUS_INSTRUMENTED,
                    "adopted_visitors": None,
                    "adoption_rate": None,
                    "suppressed": True,
                    "reason": "minimum_cohort",
                }
            else:
                adoption_stats = feature_stats.get(
                    entry.entry_id, {"adopted": 0, "signed_in_viewers": 0}
                )
                adopted = _int(adoption_stats.get("adopted", 0))
                signed_in_viewers = _int(adoption_stats.get("signed_in_viewers", 0))
                if 0 < adopted < MIN_COHORT_SIZE:
                    feature_adoption = {
                        "status": FEATURE_STATUS_INSTRUMENTED,
                        "adopted_visitors": None,
                        "adoption_rate": None,
                        "suppressed": True,
                        "reason": "minimum_cohort",
                    }
                else:
                    feature_adoption = {
                        "status": FEATURE_STATUS_INSTRUMENTED,
                        "adopted_visitors": adopted,
                        "adoption_rate": (
                            _pct(adopted, signed_in_viewers)
                            if signed_in_viewers > 0
                            else None
                        ),
                        "suppressed": False,
                        "reason": entry.feature_note,
                    }

            entries.append(
                {
                    "entry_id": entry.entry_id,
                    "title": entry.title,
                    "release_date": entry.release_date,
                    "feature_keys": list(entry.feature_keys),
                    "feature_labels": list(entry.feature_labels),
                    "state": state,
                    "suppressed": entry_suppressed,
                    "suppression_reason": suppression_reason,
                    "views": None if entry_suppressed else views,
                    "unique_visitors": None if entry_suppressed else unique_visitors,
                    "clicks": (
                        None
                        if entry_suppressed or click_metrics_suppressed
                        else clicks
                    ),
                    "unique_clickers": (
                        None
                        if entry_suppressed or click_metrics_suppressed
                        else unique_clickers
                    ),
                    "click_through_rate": (
                        None
                        if entry_suppressed or click_metrics_suppressed
                        else _pct(unique_clickers, unique_visitors)
                    ),
                    "last_event_at": _iso(last_event_at),
                    "feature_adoption": feature_adoption,
                }
            )

        catalog_order = {entry.entry_id: index for index, entry in enumerate(CHANGELOG_CATALOG)}
        entries.sort(
            key=lambda row: (
                row["state"] == "no_activity",
                -(row["views"] or 0),
                -(row["unique_visitors"] or 0),
                catalog_order[row["entry_id"]],
            )
        )

        visible_entries = len(CHANGELOG_CATALOG) - suppressed_entries
        now = datetime.now(timezone.utc)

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
                "include_internal": bool(include_internal),
                "timezone": "UTC",
            },
            "cohort": await cohort_context(db, include_internal=include_internal),
            "minimum_cohort_size": MIN_COHORT_SIZE,
            "minimum_users": MIN_COHORT_SIZE,
            "suppressed": suppressed_entries > 0,
            "suppressed_entries": suppressed_entries,
            "entries": entries,
            "totals": {
                "entries": len(CHANGELOG_CATALOG),
                "reported_entries": visible_entries,
                "suppressed_entries": suppressed_entries,
                "no_activity_entries": no_activity_entries,
                "views": reported_views,
                "clicks": reported_clicks,
            },
            "reconciliation": {
                "source": "usage_analytics",
                "actions": list(CHANGELOG_ACTIONS),
                "candidate_entries": len(CHANGELOG_CATALOG),
                "reported_entries": visible_entries,
                "suppressed_entries": suppressed_entries,
                "reported_views": reported_views,
                "reported_clicks": reported_clicks,
                "unmatched_views": _int(unmatched_by_action.get(CHANGELOG_VIEW_ACTION, 0)),
                "unmatched_clicks": _int(unmatched_by_action.get(CHANGELOG_CLICK_ACTION, 0)),
            },
            "definitions": {
                "views": (
                    "changelog_viewed events for the entry in the selected UTC range, "
                    "recorded at most once per entry per page load."
                ),
                "unique_visitors": (
                    "Distinct visitors across view events: authenticated user id, "
                    "else anonymous device fingerprint, else event id. Accepted "
                    "approximation: a visitor who views anonymously and later signs "
                    "in within the same window can count as two identities because "
                    "first-party events are not retroactively linked."
                ),
                "clicks": "changelog_item_clicked events on an entry link in the range.",
                "unique_clickers": (
                    "Distinct visitors who clicked an entry link in the range; "
                    "withheld when 1-4 unique clickers exist for a visible entry."
                ),
                "click_through_rate": (
                    "unique_clickers divided by unique_visitors, as a percentage; "
                    "withheld when 1-4 unique clickers exist."
                ),
                "feature_adoption": (
                    "Same-window correlation limited to signed-in viewers: distinct "
                    "authenticated viewers of the entry who also recorded at least "
                    "one allowlisted first-party usage event for the mapped registry "
                    "feature key inside the same UTC date range, divided by distinct "
                    "authenticated viewers of the entry in that window. Anonymous "
                    "viewers are excluded from both numerator and denominator because "
                    "first-party feature usage events carry only authenticated user "
                    "identity. Accepted approximation: anonymous-to-signed-in identity "
                    "changes are not linked; this is not causal attribution. Values "
                    "are withheld when 1-4 signed-in viewers adopted and not reported "
                    "when no first-party feature event exists."
                ),
                "suppression": (
                    f"Entries with 1-{MIN_COHORT_SIZE - 1} unique visitors, or "
                    "click-only entries with no viewers, withhold all metrics and are "
                    "counted as suppressed. For visible entries, click metrics are "
                    "withheld when 1-4 unique clickers exist and feature-adoption "
                    "values are withheld when 1-4 signed-in viewers adopted; withheld "
                    "values are excluded from totals. Zero-activity entries are shown "
                    "at zero because they identify nobody."
                ),
                "identity_linking": (
                    "No cross-device or anonymous-to-account identity merge is "
                    "performed. An anonymous visitor who later signs in can appear as "
                    "two distinct identities in the same window; this is an accepted "
                    "approximation and suppressed cohort counts cannot be derived "
                    "from reported totals."
                ),
                "cohort": (
                    "Internal/test accounts are excluded unless include_internal=true. "
                    "Consent is enforced by the first-party tracker before any event is sent."
                ),
            },
            "privacy": {
                "aggregate_only": True,
                "pii_returned": False,
                "stored_event_fields": [
                    "action",
                    "entry_id",
                    "visitor_dedup_identity",
                    "created_at",
                ],
                "stores_network_metadata": False,
                "stores_browser_agent": False,
                "stores_free_form_text": False,
            },
            "generated_at": now.isoformat(),
        }

    async def _feature_adoption_stats(
        self,
        db: AsyncSession,
        *,
        entry: ChangelogEntryDef,
        start_at: datetime,
        end_at: datetime,
        include_internal: bool,
    ) -> dict[str, int]:
        """Return signed-in viewer denominator and adopter count for one entry.

        First-party feature usage events only carry the authenticated ``user_id``;
        limiting both sides of the correlation to signed-in identities keeps the
        adoption rate truthful instead of dividing signed-in adopters by all
        viewers (including anonymous ones that can never match).
        """
        viewer = aliased(UsageAnalytics)
        viewer_identity = _identity(viewer)
        viewer_entry = viewer.event_metadata["entry_id"].as_string()
        viewer_conditions: list[Any] = [
            viewer.action == CHANGELOG_VIEW_ACTION,
            viewer.created_at >= start_at,
            viewer.created_at < end_at,
            viewer_entry == entry.entry_id,
            viewer.user_id.is_not(None),
        ]
        viewer_internal = _alias_internal_filter(viewer, include_internal=include_internal)
        if viewer_internal is not None:
            viewer_conditions.append(viewer_internal)

        signed_in_viewers = (
            await db.execute(
                select(func.count(func.distinct(viewer_identity))).where(
                    *viewer_conditions
                )
            )
        ).scalar()

        feature = aliased(UsageAnalytics)
        feature_identity = _identity(feature)
        feature_raw = func.lower(
            func.coalesce(feature.event_metadata["feature"].as_string(), feature.action)
        )
        canonical_feature = case(_FEATURE_KEY_MAP, value=feature_raw, else_=None)

        conditions: list[Any] = [
            *viewer_conditions,
            feature.user_id.is_not(None),
            feature.created_at >= start_at,
            feature.created_at < end_at,
            canonical_feature.in_(entry.feature_keys),
            feature_identity == viewer_identity,
        ]
        feature_internal = _alias_internal_filter(
            feature, include_internal=include_internal
        )
        if feature_internal is not None:
            conditions.append(feature_internal)

        adopted = (
            await db.execute(
                select(func.count(func.distinct(viewer_identity)))
                .select_from(viewer)
                .join(feature, feature_identity == viewer_identity)
                .where(*conditions)
            )
        ).scalar()
        return {
            "adopted": _int(adopted),
            "signed_in_viewers": _int(signed_in_viewers),
        }


admin_changelog_service = AdminChangelogService()
