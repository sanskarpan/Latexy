"""First-party feature request voting board (issue #2162).

Adds two additive tables:

* ``feature_requests`` stores a bounded, sanitized public or tenant-scoped
  product request. Tenant scope is enforced by a check constraint so a public
  row can never carry a tenant id and a tenant row always carries one.
* ``feature_request_votes`` stores one vote per user per request with a
  unique ``(request_id, user_id)`` constraint so repeated votes are idempotent.

A tenant deletion nulls ``feature_requests.tenant_id`` via the foreign key. The
trigger below keeps the visibility/tenant check valid by turning the affected
row into a soft-deleted public row instead of failing the tenant deletion.

No seed rows are written. The migration is additive and reversible and depends
on the in-progress 0119 parent chain without creating placeholder revisions.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0120_feature_voting"
down_revision = "0119_product_feedback"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "feature_requests",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "author_user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "visibility",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'public'"),
        ),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("tenants.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'open'"),
        ),
        sa.Column(
            "merged_into_request_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("feature_requests.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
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
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("moderated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "moderated_by",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "length(trim(title)) BETWEEN 5 AND 160",
            name="ck_feature_requests_title",
        ),
        sa.CheckConstraint(
            "length(trim(body)) BETWEEN 20 AND 4000",
            name="ck_feature_requests_body",
        ),
        sa.CheckConstraint(
            "visibility IN ('public', 'tenant')",
            name="ck_feature_requests_visibility",
        ),
        sa.CheckConstraint(
            "(visibility = 'public' AND tenant_id IS NULL) "
            "OR (visibility = 'tenant' AND tenant_id IS NOT NULL)",
            name="ck_feature_requests_visibility_tenant",
        ),
        sa.CheckConstraint(
            "status IN ('open', 'under_review', 'planned', 'in_progress', "
            "'completed', 'declined', 'duplicate')",
            name="ck_feature_requests_status",
        ),
        sa.CheckConstraint(
            "merged_into_request_id IS NULL OR merged_into_request_id <> id",
            name="ck_feature_requests_merge_not_self",
        ),
        sa.CheckConstraint("version >= 1", name="ck_feature_requests_version"),
    )
    op.create_index(
        "idx_feature_requests_visibility_status_created",
        "feature_requests",
        ["visibility", "status", "created_at"],
    )
    op.create_index(
        "idx_feature_requests_tenant_status_created",
        "feature_requests",
        ["tenant_id", "status", "created_at"],
    )
    op.create_index(
        "idx_feature_requests_author_created",
        "feature_requests",
        ["author_user_id", "created_at"],
    )
    op.create_index(
        "idx_feature_requests_merged_into",
        "feature_requests",
        ["merged_into_request_id"],
    )

    op.create_table(
        "feature_request_votes",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column(
            "request_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("feature_requests.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "request_id",
            "user_id",
            name="uq_feature_request_votes_request_user",
        ),
    )
    op.create_index(
        "idx_feature_request_votes_request_created",
        "feature_request_votes",
        ["request_id", "created_at"],
    )
    op.create_index(
        "idx_feature_request_votes_user_created",
        "feature_request_votes",
        ["user_id", "created_at"],
    )

    # Tenant deletion performs ON DELETE SET NULL on tenant_id. The check
    # constraint requires tenant rows to have a tenant id, so soften the row
    # into a non-public soft-deleted row when the foreign key action clears it.
    op.execute(
        """
        CREATE FUNCTION latexy_feature_requests_tenant_soften()
        RETURNS trigger AS $$
        BEGIN
            IF OLD.visibility = 'tenant'
               AND NEW.visibility = 'tenant'
               AND NEW.tenant_id IS NULL THEN
                NEW.visibility := 'public';
                NEW.deleted_at := COALESCE(NEW.deleted_at, now());
                NEW.updated_at := now();
                NEW.version := NEW.version + 1;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER feature_requests_tenant_soften
        BEFORE UPDATE OF tenant_id ON feature_requests
        FOR EACH ROW EXECUTE FUNCTION latexy_feature_requests_tenant_soften();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS feature_requests_tenant_soften ON feature_requests")
    op.execute("DROP FUNCTION IF EXISTS latexy_feature_requests_tenant_soften()")

    op.drop_index(
        "idx_feature_request_votes_user_created",
        table_name="feature_request_votes",
    )
    op.drop_index(
        "idx_feature_request_votes_request_created",
        table_name="feature_request_votes",
    )
    op.drop_table("feature_request_votes")

    op.drop_index("idx_feature_requests_merged_into", table_name="feature_requests")
    op.drop_index("idx_feature_requests_author_created", table_name="feature_requests")
    op.drop_index(
        "idx_feature_requests_tenant_status_created", table_name="feature_requests"
    )
    op.drop_index(
        "idx_feature_requests_visibility_status_created", table_name="feature_requests"
    )
    op.drop_table("feature_requests")
