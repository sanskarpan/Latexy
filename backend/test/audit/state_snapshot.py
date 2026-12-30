"""Exact table snapshot/restore for local-only audit mutations.

The #2359 brief requires admin/global mutations to be executed against the
local test database, observed, then restored byte-for-byte.  This helper takes a
full copy of the affected tables, lets the endpoint run, and rewrites only the
tables whose contents changed.  ``session_replication_role = replica`` is used
only inside the local test transaction so append-only audit guards and circular
FKs do not block an exact restore.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# Tables that any admin/global mutation in the #2359 inventory can touch.
# Ordinary user-owned rows are scoped by the fixture factory instead.
GLOBAL_TABLES: tuple[str, ...] = (
    "feature_flags",
    "plan_features",
    "role_features",
    "plan_catalog",
    "plan_quota_overrides",
    "admin_alerts",
    "admin_incidents",
    "admin_saved_views",
    "admin_segments",
    "admin_experiments",
    "admin_approvals",
    "admin_refund_requests",
    "gdpr_requests",
    "gdpr_legal_holds",
    "legal_cases",
    "legal_case_exports",
    "abuse_review_items",
    "feature_cohorts",
    "feature_cohort_members",
    "feature_cohort_flag_mappings",
    "admin_view_as_sessions",
    "snippets",
    "career_roles",
    "career_transitions",
    "retention_policies",
    "admin_audit_log",
    "admin_daily_metrics",
    "payments",
    "payment_refunds",
    "subscriptions",
    "subscription_history",
    "billing_webhook_events",
    "document_email_deliveries",
    "email_delivery_events",
    "render_artifact_manifests",
    "job_finalizations",
    "compilations",
    "snippet_installs",
    "snippet_upvotes",
    "admin_user_notes",
    "admin_user_tags",
)


def _table(name: str):
    from sqlalchemy.dialects.postgresql import JSONB

    from app.database import models as _models  # noqa: F401
    from app.database.connection import Base

    table = Base.metadata.tables[name]
    # A JSONB column bound to Python ``None`` otherwise writes JSON ``null``
    # (the string "null"), not SQL NULL.  The exact-restore path must preserve
    # SQL NULLs, and several check constraints distinguish the two.
    for column in table.columns:
        if isinstance(column.type, JSONB) and not column.type.none_as_null:
            column.type = JSONB(none_as_null=True)
    return table


def _row_key(row: dict[str, Any]) -> str:
    return json.dumps(row, default=str, sort_keys=True)


@dataclass
class TableSnapshot:
    tables: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def differs(self, table: str, current: list[dict[str, Any]]) -> bool:
        before = sorted(_row_key(row) for row in self.tables.get(table, []))
        after = sorted(_row_key(row) for row in current)
        return before != after


async def snapshot_tables(
    session_factory: async_sessionmaker[AsyncSession],
    tables: Iterable[str] = GLOBAL_TABLES,
) -> TableSnapshot:
    snap = TableSnapshot()
    async with session_factory() as session:
        for name in tables:
            table = _table(name)
            result = await session.execute(select(table))
            snap.tables[name] = [dict(row._mapping) for row in result.fetchall()]
    return snap


async def current_table(
    session_factory: async_sessionmaker[AsyncSession], table_name: str
) -> list[dict[str, Any]]:
    async with session_factory() as session:
        table = _table(table_name)
        result = await session.execute(select(table))
        return [dict(row._mapping) for row in result.fetchall()]


async def restore_tables(
    session_factory: async_sessionmaker[AsyncSession],
    snapshot: TableSnapshot,
    tables: Iterable[str] | None = None,
) -> dict[str, int]:
    """Restore saved rows for the requested tables and return restored counts."""

    names = list(tables) if tables is not None else list(snapshot.tables)
    restored: dict[str, int] = {}
    async with session_factory() as session:
        async with session.begin():
            await session.execute(text("SET LOCAL session_replication_role = replica"))
            for name in names:
                table = _table(name)
                await session.execute(table.delete())
                rows = snapshot.tables.get(name, [])
                if rows:
                    await session.execute(table.insert(), rows)
                restored[name] = len(rows)
    return restored


async def diff_and_restore(
    session_factory: async_sessionmaker[AsyncSession],
    snapshot: TableSnapshot,
) -> dict[str, int]:
    """Restore only tables whose contents changed since the snapshot."""

    changed: list[str] = []
    async with session_factory() as session:
        for name, before_rows in snapshot.tables.items():
            table = _table(name)
            result = await session.execute(select(table))
            after_rows = [dict(row._mapping) for row in result.fetchall()]
            if snapshot.differs(name, after_rows):
                changed.append(name)
    if not changed:
        return {}
    return await restore_tables(session_factory, snapshot, changed)


async def audit_log_count(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as session:
        return int(await session.scalar(text("SELECT count(*) FROM admin_audit_log")) or 0)


async def count_table(session_factory: async_sessionmaker[AsyncSession], table_name: str) -> int:
    async with session_factory() as session:
        return int(await session.scalar(text(f'SELECT count(*) FROM "{table_name}"')) or 0)
