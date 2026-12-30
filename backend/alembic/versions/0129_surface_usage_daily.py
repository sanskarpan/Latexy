"""Aggregate daily usage for the public API, browser extension and TUI (#2083).

The table stores only a UTC day, surface enum, canonical route template,
status class, account id and aggregate counters. It deliberately contains no
API key or key prefix, request/response body, IP address, user agent, device
id or raw route parameter. Rows are incremented in place by the surface usage
middleware; there is no pre-instrumentation history to backfill.

This revision chains to the branch-local integration parent
``0124_campaign_cost_reporting``. Integration re-chains this revision if
numbering changes.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0129_surface_usage_daily"
down_revision = "0124_campaign_cost_reporting"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "surface_usage_daily",
        sa.Column(
            "id",
            sa.UUID(as_uuid=False),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("surface", sa.String(length=32), nullable=False),
        sa.Column("route", sa.String(length=128), nullable=False),
        sa.Column("status_class", sa.String(length=3), nullable=False),
        sa.Column(
            "user_id",
            sa.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("requests", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("quota_units", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("metered_requests", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column(
            "last_request_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "surface IN ('public_api', 'browser_extension', 'tui')",
            name="ck_surface_usage_daily_surface",
        ),
        sa.CheckConstraint(
            "status_class IN ('2xx', '3xx', '4xx', '5xx')",
            name="ck_surface_usage_daily_status_class",
        ),
        sa.CheckConstraint(
            "length(btrim(route)) BETWEEN 1 AND 128",
            name="ck_surface_usage_daily_route",
        ),
        sa.CheckConstraint(
            "requests > 0",
            name="ck_surface_usage_daily_requests_positive",
        ),
        sa.CheckConstraint(
            "quota_units >= 0",
            name="ck_surface_usage_daily_quota_units_nonnegative",
        ),
        sa.CheckConstraint(
            "metered_requests >= 0",
            name="ck_surface_usage_daily_metered_requests_nonnegative",
        ),
        sa.UniqueConstraint(
            "day",
            "surface",
            "route",
            "status_class",
            "user_id",
            name="uq_surface_usage_daily_dimension",
        ),
    )
    op.create_index(
        "idx_surface_usage_daily_surface_day",
        "surface_usage_daily",
        ["surface", "day"],
    )


def downgrade() -> None:
    op.drop_index(
        "idx_surface_usage_daily_surface_day",
        table_name="surface_usage_daily",
    )
    op.drop_table("surface_usage_daily")
