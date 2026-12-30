"""Campaign cost ledger and first-touch ROI reporting (#2070).

Adds ``campaign_costs`` for admin-entered/imported paid-media spend. Each row
is scoped to a campaign/source period and stores an integer minor-unit amount
plus an ISO-4217 currency and bounded notes; it never stores customer PII,
payment credentials, or document content. Corrections are audited in the
existing append-only ``admin_audit_log``.

This revision intentionally chains to the integration parent
``0123_tenant_benchmark_opt_in``; the intermediate parent revisions are not
declared here as placeholders. The table creation is additive and reversible.

NOTE: 0123_tenant_benchmark_opt_in is supplied by the sibling migration wave;
integration re-chains this revision if numbering changes.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0124_campaign_cost_reporting"
down_revision = "0123_tenant_benchmark_opt_in"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "campaign_costs",
        sa.Column(
            "id",
            sa.UUID(as_uuid=False),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("campaign", sa.String(64), nullable=False),
        sa.Column("source", sa.String(64), nullable=True),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("spend_minor", sa.BigInteger(), nullable=False),
        sa.Column(
            "currency",
            sa.String(3),
            nullable=False,
            server_default="INR",
        ),
        sa.Column("notes", sa.String(500), nullable=True),
        sa.Column("created_by", sa.String(36), nullable=True),
        sa.Column("updated_by", sa.String(36), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "spend_minor > 0",
            name="ck_campaign_costs_spend_positive",
        ),
        sa.CheckConstraint(
            "length(trim(campaign)) BETWEEN 1 AND 64",
            name="ck_campaign_costs_campaign",
        ),
        sa.CheckConstraint(
            "source IS NULL OR length(trim(source)) BETWEEN 1 AND 64",
            name="ck_campaign_costs_source",
        ),
        sa.CheckConstraint(
            "currency ~ '^[A-Z]{3}$'",
            name="ck_campaign_costs_currency",
        ),
        sa.CheckConstraint(
            "period_end >= period_start AND period_end - period_start <= 366",
            name="ck_campaign_costs_period",
        ),
        sa.CheckConstraint(
            "notes IS NULL OR length(notes) <= 500",
            name="ck_campaign_costs_notes",
        ),
    )
    op.create_index(
        "idx_campaign_costs_period",
        "campaign_costs",
        ["period_start", "period_end"],
    )
    op.create_index(
        "idx_campaign_costs_campaign",
        "campaign_costs",
        ["campaign"],
    )
    op.create_index(
        "idx_campaign_costs_currency_period",
        "campaign_costs",
        ["currency", "period_start", "period_end"],
    )
    # Replay/duplicate protection: one ledger row per campaign/source/period/
    # currency. COALESCE keeps a missing source in the same uniqueness domain as
    # an explicit source instead of being treated as always-distinct NULL.
    op.create_index(
        "uq_campaign_costs_natural_key",
        "campaign_costs",
        [
            "campaign",
            sa.text("COALESCE(source, '')"),
            "period_start",
            "period_end",
            "currency",
        ],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(
        "uq_campaign_costs_natural_key",
        table_name="campaign_costs",
    )
    op.drop_index(
        "idx_campaign_costs_currency_period",
        table_name="campaign_costs",
    )
    op.drop_index(
        "idx_campaign_costs_campaign",
        table_name="campaign_costs",
    )
    op.drop_index(
        "idx_campaign_costs_period",
        table_name="campaign_costs",
    )
    op.drop_table("campaign_costs")
