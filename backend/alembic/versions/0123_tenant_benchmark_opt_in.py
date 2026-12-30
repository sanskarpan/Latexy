"""Explicit tenant opt-in for the cross-tenant aggregate benchmark.

Missing rows mean "unknown" and are excluded by the benchmark (fail closed).
There is intentionally no backfill: existing tenants are not opted in implicitly.
Only the tenant UUID, the explicit boolean opt-in state and the last update
timestamp are stored.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0123_tenant_benchmark_opt_in"
down_revision = "0122_synthetic_checks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tenant_benchmark_opt_ins",
        sa.Column(
            "tenant_id",
            sa.UUID(as_uuid=False),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("opted_in", sa.Boolean(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "idx_tenant_benchmark_opt_ins_opted_in",
        "tenant_benchmark_opt_ins",
        ["opted_in"],
    )


def downgrade() -> None:
    op.drop_index(
        "idx_tenant_benchmark_opt_ins_opted_in",
        table_name="tenant_benchmark_opt_ins",
    )
    op.drop_table("tenant_benchmark_opt_ins")
