"""Server allowlist for changelog entries and their feature mappings.

The public changelog lives in ``frontend/src/data/changelog.ts``.  This module
mirrors only the stable slug ids plus the public title/date needed by the admin
adoption report.  Tracking endpoints accept an id only when it appears here, so
a client can never store arbitrary content, titles, URLs or free-form text in
``usage_analytics``.

Each entry optionally maps to one or more registry feature keys for same-window
feature adoption.  Entries that are infrastructure/design/admin work or whose
feature has no first-party usage event are marked explicitly instead of being
reported as zero adoption.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from ..core.feature_registry import get_feature

CHANGELOG_VIEW_ACTION: Final = "changelog_viewed"
CHANGELOG_CLICK_ACTION: Final = "changelog_item_clicked"
CHANGELOG_ACTIONS: Final[tuple[str, ...]] = (
    CHANGELOG_VIEW_ACTION,
    CHANGELOG_CLICK_ACTION,
)
CHANGELOG_EVENT_ACTIONS: Final[dict[str, str]] = {
    "view": CHANGELOG_VIEW_ACTION,
    "click": CHANGELOG_CLICK_ACTION,
}

FEATURE_STATUS_INSTRUMENTED: Final = "instrumented"
FEATURE_STATUS_NOT_INSTRUMENTED: Final = "not_instrumented"
FEATURE_STATUS_NOT_MAPPED: Final = "not_mapped"


@dataclass(frozen=True)
class ChangelogEntryDef:
    entry_id: str
    title: str
    release_date: str
    feature_keys: tuple[str, ...] = ()
    feature_status: str = FEATURE_STATUS_NOT_MAPPED
    feature_note: str | None = None

    @property
    def feature_labels(self) -> tuple[str, ...]:
        labels: list[str] = []
        for key in self.feature_keys:
            feature = get_feature(key)
            labels.append(feature.label if feature is not None else key)
        return tuple(labels)


# Order mirrors frontend/src/data/changelog.ts (newest first).  A backend test
# asserts the two id lists stay in sync.
CHANGELOG_CATALOG: Final[tuple[ChangelogEntryDef, ...]] = (
    ChangelogEntryDef(
        entry_id="ats-score-card-page-count",
        title="ATS Score Card & Page-Count Guidance",
        release_date="August 24, 2026",
        feature_keys=("ats_score",),
        feature_status=FEATURE_STATUS_NOT_INSTRUMENTED,
        feature_note=(
            "ATS scoring is emitted to PostHog only and has no first-party "
            "usage_analytics feature event; adoption is not reported rather "
            "than shown as a false zero."
        ),
    ),
    ChangelogEntryDef(
        entry_id="onboarding-workspace-redesign",
        title="Onboarding & Workspace Redesign",
        release_date="August 12, 2026",
        feature_note=(
            "Cross-cutting onboarding and workspace redesign; not a single "
            "registry feature."
        ),
    ),
    ChangelogEntryDef(
        entry_id="overleaf-style-studio-rebuild",
        title="Overleaf-Style Studio Rebuild",
        release_date="August 08, 2026",
        feature_keys=("compile",),
        feature_status=FEATURE_STATUS_INSTRUMENTED,
    ),
    ChangelogEntryDef(
        entry_id="guided-optimization-project-import",
        title="Guided Optimization & Project Import",
        release_date="August 02, 2026",
        feature_keys=("llm_optimize",),
        feature_status=FEATURE_STATUS_INSTRUMENTED,
        feature_note=(
            "Optimization usage is measured; GitHub/URL project import has no "
            "first-party feature event."
        ),
    ),
    ChangelogEntryDef(
        entry_id="admin-control-plane",
        title="Admin Control Plane",
        release_date="July 25, 2026",
        feature_note="Admin-only control plane; not an end-user feature to measure.",
    ),
    ChangelogEntryDef(
        entry_id="production-readiness-layer",
        title="Production Readiness Layer",
        release_date="July 03, 2026",
        feature_note="Infrastructure and observability work; no end-user feature event.",
    ),
    ChangelogEntryDef(
        entry_id="premium-frontend-system",
        title="New Premium Frontend System",
        release_date="March 06, 2026",
        feature_note="Design-system and marketing rebuild; no single registry feature.",
    ),
    ChangelogEntryDef(
        entry_id="expanded-job-event-streaming",
        title="Expanded Job Event Streaming",
        release_date="March 04, 2026",
        feature_note="Queue and streaming infrastructure; no end-user feature event.",
    ),
    ChangelogEntryDef(
        entry_id="byok-provider-enhancements",
        title="BYOK Provider Enhancements",
        release_date="March 01, 2026",
        feature_keys=("byok",),
        feature_status=FEATURE_STATUS_NOT_INSTRUMENTED,
        feature_note=(
            "BYOK has no first-party usage_analytics feature event; adoption is "
            "not reported rather than inferred from keys or billing."
        ),
    ),
)

CATALOG_BY_ID: Final[dict[str, ChangelogEntryDef]] = {
    entry.entry_id: entry for entry in CHANGELOG_CATALOG
}
CHANGELOG_ENTRY_IDS: Final[frozenset[str]] = frozenset(CATALOG_BY_ID)
CHANGELOG_INSTRUMENTED_FEATURE_KEYS: Final[frozenset[str]] = frozenset(
    key
    for entry in CHANGELOG_CATALOG
    if entry.feature_status == FEATURE_STATUS_INSTRUMENTED
    for key in entry.feature_keys
)


def is_allowed_changelog_entry(entry_id: object) -> bool:
    """Return True only for an allowlisted, stable changelog entry id."""
    return isinstance(entry_id, str) and entry_id in CHANGELOG_ENTRY_IDS


def get_changelog_entry(entry_id: object) -> ChangelogEntryDef | None:
    """Look up a catalog entry by id without raising on untrusted input."""
    if not isinstance(entry_id, str):
        return None
    return CATALOG_BY_ID.get(entry_id)
