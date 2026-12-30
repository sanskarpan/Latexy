"""Bounded vocabulary for client-originated first-party analytics.

The generic ``POST /analytics/track`` and ``POST /analytics/track/feature-usage``
endpoints are reachable by any authenticated browser session. Without a
server-side vocabulary, a caller could create unlimited ``usage_analytics``
actions or feature labels and poison top-feature, recent-event and saved-segment
queries (audit AS-09).

Only the explicit names below are accepted. Server-owned product milestones are
written by trusted service code and do not need to pass through these endpoints.
"""

from __future__ import annotations

from typing import Final

from ..core.feature_registry import all_feature_keys

# Client-originated event names. These mirror the documented browser PostHog
# taxonomy and intentionally exclude server-owned milestones (compile, export,
# resume_created, ...) that must be written by their owning service.
CLIENT_EVENT_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        "signup",
        "login",
        "share_viewed",
        "checkout_started",
        "upgrade_clicked",
        "ats_score",
        "cover_letter",
        "interview_prep",
        "publication_inserted",
        "error",
    }
)

# Feature labels the browser already sends plus every registry feature key.
# The legacy labels are the ones used by the shipped client today; registry keys
# keep admin feature adoption/report segmentation addressable.
LEGACY_FEATURE_LABELS: Final[frozenset[str]] = frozenset(
    {
        "compile",
        "optimize",
        "ai_optimization",
        "cover_letter_generation",
        "interview_prep",
        "career_paths",
    }
)
ALLOWED_FEATURE_LABELS: Final[frozenset[str]] = (
    LEGACY_FEATURE_LABELS | frozenset(all_feature_keys())
)


def is_allowed_client_event(event_type: str) -> bool:
    """Return True only for an explicit client event vocabulary entry."""
    return event_type in CLIENT_EVENT_ACTIONS


def is_allowed_feature_label(feature: str) -> bool:
    """Return True only for a registered feature key or shipped client label."""
    return feature in ALLOWED_FEATURE_LABELS
