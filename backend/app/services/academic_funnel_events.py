"""Shared event names and writers for the academic CV adoption funnel.

The events are stored in the existing ``usage_analytics`` table using the
existing JSON metadata column; no new table or migration is needed. Event
metadata is intentionally limited to bounded enums, booleans, counts and opaque
internal record ids where needed for reconciliation. ORCID iDs, publication
titles/authors/venues/DOIs, résumé text and role descriptions are never written
to analytics.
"""

from __future__ import annotations

from typing import Any, Optional

from ..core.logging import get_logger
from .analytics_service import analytics_service

logger = get_logger(__name__)

ACADEMIC_CV_DETECTED_ACTION = "academic_cv_detected"
ACADEMIC_CV_CONVERTED_ACTION = "academic_cv_converted"
ORCID_IMPORT_SUCCEEDED_ACTION = "orcid_import_succeeded"
ORCID_IMPORT_FAILED_ACTION = "orcid_import_failed"
PUBLICATION_INSERTED_ACTION = "publication_inserted"

ACADEMIC_FUNNEL_ACTIONS = frozenset(
    {
        ACADEMIC_CV_DETECTED_ACTION,
        ACADEMIC_CV_CONVERTED_ACTION,
        ORCID_IMPORT_SUCCEEDED_ACTION,
        ORCID_IMPORT_FAILED_ACTION,
        PUBLICATION_INSERTED_ACTION,
    }
)


async def record_academic_event(
    event_type: str,
    *,
    user_id: Optional[str],
    metadata: Optional[dict[str, Any]] = None,
) -> None:
    """Write one academic-funnel event in its own session.

    Anonymous requests have no user to attribute; they are skipped so the funnel
    remains a distinct-user aggregate without persisting device or IP identity.
    Analytics failures are swallowed so instrumenting a request never breaks
    the underlying product action.
    """
    if not user_id:
        return
    try:
        await analytics_service.track_event_in_own_session(
            event_type=event_type,
            user_id=user_id,
            metadata=metadata,
        )
    except Exception as exc:  # pragma: no cover - defensive; writer swallows too
        logger.warning(
            "Failed to record academic funnel event %s (%s)",
            event_type,
            type(exc).__name__,
        )
