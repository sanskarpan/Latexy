"""Product feedback inbox storage (issue #2160).

Adds the first-party ``product_feedback`` table. It intentionally stores no IP
address, user-agent string, email, secret or document-content column: only the
bounded message, allowlisted category/status, tags, server-resolved tenant and
a consent-verified analytics session identifier. This migration is additive and
reversible and depends on the in-progress 0118 migration chain.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0119_product_feedback"
down_revision = "0118_in_app_surveys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "product_feedback",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True, nullable=False),
        sa.Column(
            "submitter_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("tenants.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="new"),
        sa.Column(
            "assignee_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "tags",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("route", sa.String(length=128), nullable=True),
        sa.Column("analytics_session_id", sa.String(length=128), nullable=True),
        sa.Column(
            "analytics_consent_granted",
            sa.Boolean(),
            nullable=False,
            server_default="false",
        ),
        sa.Column("consent_recorded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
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
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "resolved_by",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.CheckConstraint(
            "category IN ('bug', 'feature_request', 'ux', 'performance', 'billing', 'other')",
            name="ck_product_feedback_category",
        ),
        sa.CheckConstraint(
            "length(trim(message)) BETWEEN 10 AND 4000",
            name="ck_product_feedback_message",
        ),
        sa.CheckConstraint(
            "status IN ('new', 'triaged', 'in_progress', 'resolved', 'closed', 'duplicate')",
            name="ck_product_feedback_status",
        ),
        sa.CheckConstraint("version >= 1", name="ck_product_feedback_version"),
        sa.CheckConstraint(
            "jsonb_typeof(tags) = 'array' AND jsonb_array_length(tags) <= 8",
            name="ck_product_feedback_tags",
        ),
        sa.CheckConstraint(
            "route IS NULL OR (char_length(route) <= 128 AND left(route, 1) = '/' "
            "AND position('?' in route) = 0 AND position('#' in route) = 0 "
            "AND route !~ '[[:space:]]')",
            name="ck_product_feedback_route",
        ),
        sa.CheckConstraint(
            "analytics_session_id IS NULL OR "
            "analytics_session_id ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'",
            name="ck_product_feedback_analytics_session",
        ),
    )
    op.create_index("ix_product_feedback_submitter_user_id", "product_feedback", ["submitter_user_id"])
    op.create_index("ix_product_feedback_tenant_id", "product_feedback", ["tenant_id"])
    op.create_index("ix_product_feedback_assignee_user_id", "product_feedback", ["assignee_user_id"])
    op.create_index(
        "idx_product_feedback_status_created", "product_feedback", ["status", "created_at"]
    )
    op.create_index(
        "idx_product_feedback_assignee_created",
        "product_feedback",
        ["assignee_user_id", "created_at"],
    )
    op.create_index(
        "idx_product_feedback_tenant_created", "product_feedback", ["tenant_id", "created_at"]
    )
    op.create_index(
        "idx_product_feedback_tags",
        "product_feedback",
        ["tags"],
        postgresql_using="gin",
    )


def downgrade() -> None:
    op.drop_index("idx_product_feedback_tags", table_name="product_feedback")
    op.drop_index("idx_product_feedback_tenant_created", table_name="product_feedback")
    op.drop_index("idx_product_feedback_assignee_created", table_name="product_feedback")
    op.drop_index("idx_product_feedback_status_created", table_name="product_feedback")
    op.drop_index("ix_product_feedback_assignee_user_id", table_name="product_feedback")
    op.drop_index("ix_product_feedback_tenant_id", table_name="product_feedback")
    op.drop_index("ix_product_feedback_submitter_user_id", table_name="product_feedback")
    op.drop_table("product_feedback")
