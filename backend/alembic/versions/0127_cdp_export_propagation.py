"""Lifecycle-only PostHog CDP propagation outbox (#2172).

Adds ``posthog_propagation_jobs`` for idempotent opt-out and account-deletion
propagation. Rows carry only an action, a one-way subject digest, an optional
opaque subject UUID, bounded status/attempt metadata and timestamps — no email,
name, document content, provider payload or destination secret. The table is
additive and reversible.

This revision intentionally chains to the integration parent
``0124_campaign_cost_reporting``; the intermediate parent revisions are not
declared here as placeholders. Integration re-chains this revision if numbering
changes.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0127_cdp_export_propagation"
down_revision = "0124_campaign_cost_reporting"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "posthog_propagation_jobs",
        sa.Column(
            "id",
            sa.UUID(as_uuid=False),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("subject_digest", sa.String(64), nullable=False),
        sa.Column("subject_id", sa.UUID(as_uuid=False), nullable=True),
        sa.Column(
            "status",
            sa.String(16),
            nullable=False,
            server_default="pending",
        ),
        sa.Column(
            "attempts",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column("last_error_code", sa.String(64), nullable=True),
        sa.Column("requested_by", sa.String(36), nullable=True),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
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
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "action IN ('deletion', 'opt_out')",
            name="ck_posthog_propagation_jobs_action",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'completed', 'failed')",
            name="ck_posthog_propagation_jobs_status",
        ),
        sa.CheckConstraint(
            "attempts >= 0",
            name="ck_posthog_propagation_jobs_attempts",
        ),
        sa.UniqueConstraint(
            "action",
            "subject_digest",
            name="uq_posthog_propagation_jobs_action_subject_digest",
        ),
    )
    op.create_index(
        "idx_posthog_propagation_jobs_status_next_attempt",
        "posthog_propagation_jobs",
        ["status", "next_attempt_at"],
    )
    op.create_index(
        "idx_posthog_propagation_jobs_created_at",
        "posthog_propagation_jobs",
        ["created_at"],
    )
    op.create_index(
        "idx_posthog_propagation_jobs_action_status",
        "posthog_propagation_jobs",
        ["action", "status"],
    )


def downgrade() -> None:
    op.drop_index(
        "idx_posthog_propagation_jobs_action_status",
        table_name="posthog_propagation_jobs",
    )
    op.drop_index(
        "idx_posthog_propagation_jobs_created_at",
        table_name="posthog_propagation_jobs",
    )
    op.drop_index(
        "idx_posthog_propagation_jobs_status_next_attempt",
        table_name="posthog_propagation_jobs",
    )
    op.drop_table("posthog_propagation_jobs")
