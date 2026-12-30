"""Plan-aware retention for optimization history and checkpoints.

``historyRetention`` is customer-facing copy (None / 30 days / 365 days). This
service makes it an enforced meter:

* read paths only expose rows inside the effective plan's window, so a downgrade
  takes effect immediately even before the next purge;
* the scheduled worker deletes older ``optimizations`` rows in bounded batches,
  including checkpoint rows. The current resume source is never deleted, so a
  user keeps their document while losing paid history beyond their plan.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import get_history_retention_days
from ..core.logging import get_logger
from ..database.models import Optimization

logger = get_logger(__name__)


def _now(now: datetime | None = None) -> datetime:
    value = now or datetime.now(timezone.utc)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def history_retention_cutoff(plan_id: str | None, *, now: datetime | None = None) -> datetime:
    """Oldest timestamp a plan may still read. Free/0 days means "now".

    A zero-day plan therefore exposes no historical rows while leaving the
    current resume and its live source untouched.
    """
    current = _now(now)
    days = get_history_retention_days(plan_id)
    if days <= 0:
        return current
    return current - timedelta(days=days)


def history_retention_days(plan_id: str | None) -> int:
    """Expose the enforced window for API copy and tests."""
    return get_history_retention_days(plan_id)


async def purge_user_history(
    db: AsyncSession,
    *,
    user_id: str,
    plan_id: str | None,
    now: datetime | None = None,
    batch_limit: int = 500,
) -> int:
    """Delete one user's expired optimization history in one bounded batch.

    Active legal holds take precedence over retention: held owners are skipped.
    """
    from . import legal_service

    if await legal_service.is_user_held(db, user_id):
        return 0
    cutoff = history_retention_cutoff(plan_id, now=now)
    ids = (
        select(Optimization.id)
        .where(
            Optimization.user_id == user_id,
            Optimization.created_at < cutoff,
            Optimization.user_id.not_in(legal_service.active_held_users_subquery()),
        )
        .order_by(Optimization.created_at)
        .limit(max(1, min(int(batch_limit), 1000)))
    )
    result = await db.execute(delete(Optimization).where(Optimization.id.in_(ids)))
    return int(result.rowcount or 0)


async def purge_expired_history(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    user_limit: int = 200,
    batch_limit: int = 500,
    only_user_ids: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Purge expired history for a bounded set of users and report per-plan counts.

    The user set is derived from rows that could already be expired under the
    shortest configured window (or restricted to ``only_user_ids``). Effective
    plans come from the same resolver as enforcement, so a past-due or
    trial-expired account is purged at Free retention even when its stored SKU
    still says Pro.
    """
    from . import legal_service
    from .entitlement_service import entitlement_service

    current = _now(now)
    shortest_window = min(
        get_history_retention_days(plan) for plan in ("free", "basic", "pro", "byok", "team")
    )
    candidates = select(Optimization.user_id).where(
        Optimization.user_id.is_not(None),
        Optimization.created_at < current - timedelta(days=shortest_window),
        Optimization.user_id.not_in(legal_service.active_held_users_subquery()),
    )
    if only_user_ids is not None:
        candidates = candidates.where(Optimization.user_id.in_(tuple(only_user_ids)))
    candidates = candidates.distinct().limit(max(1, min(int(user_limit), 1000)))
    user_ids = [row[0] for row in (await db.execute(candidates)).all() if row[0]]
    by_plan: dict[str, int] = {}
    total = 0
    for user_id in user_ids:
        try:
            state = await entitlement_service.resolve_effective_plan_state(str(user_id), None)
            deleted = await purge_user_history(
                db, user_id=str(user_id), plan_id=state.effective_plan,
                now=current, batch_limit=batch_limit,
            )
            if deleted:
                by_plan[state.effective_plan] = by_plan.get(state.effective_plan, 0) + deleted
                total += deleted
            await db.commit()
        except Exception as exc:
            # One malformed account must not stop the whole retention pass.
            logger.warning(
                "Plan history retention failed for one account",
                extra={"error_type": type(exc).__name__},
            )
            await db.rollback()
    return {"users_scanned": len(user_ids), "deleted": total, "by_plan": by_plan}
