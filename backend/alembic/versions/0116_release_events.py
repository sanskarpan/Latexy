"""Release markers for admin charts (issue #2062).

Append-only record of production deployment events. Rows are written by the
signed internal deploy hook or the audited admin endpoint and are never
updated or deleted through application code. The trigger enforces that at the
database layer as well, matching ``admin_audit_log`` from migration 0077.

The migration is additive and reversible; it creates only the new
``deployment_events`` table, its indexes, and the append-only trigger.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0116_release_events"
down_revision = "0115_pdf_accessibility_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "deployment_events",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column("commit_sha", sa.String(40), nullable=False),
        sa.Column("environment", sa.String(32), nullable=False),
        sa.Column("deployed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("release_label", sa.String(120), nullable=True),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("idempotency_key", sa.String(160), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "commit_sha ~ '^[0-9a-f]{40}$'",
            name="ck_deployment_events_commit_sha",
        ),
        sa.CheckConstraint(
            "environment IN ('production')",
            name="ck_deployment_events_environment",
        ),
        sa.CheckConstraint(
            "release_label IS NULL OR (char_length(btrim(release_label)) BETWEEN 1 AND 120)",
            name="ck_deployment_events_release_label",
        ),
        sa.CheckConstraint(
            "source IN ('admin_manual', 'deploy_hook')",
            name="ck_deployment_events_source",
        ),
        sa.CheckConstraint(
            "char_length(btrim(idempotency_key)) BETWEEN 1 AND 160",
            name="ck_deployment_events_idempotency_key",
        ),
        sa.UniqueConstraint(
            "idempotency_key",
            name="uq_deployment_events_idempotency_key",
        ),
    )
    op.create_index(
        "idx_deployment_events_environment_deployed_at",
        "deployment_events",
        ["environment", "deployed_at"],
    )
    op.create_index(
        "idx_deployment_events_commit_sha",
        "deployment_events",
        ["commit_sha"],
    )

    # Append-only at the storage layer: neither the hook nor an admin endpoint
    # may rewrite or delete a recorded release marker.
    op.execute(
        """
        CREATE FUNCTION latexy_deployment_events_append_only()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'deployment_events is append-only';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER deployment_events_append_only
        BEFORE UPDATE OR DELETE ON deployment_events
        FOR EACH ROW EXECUTE FUNCTION latexy_deployment_events_append_only();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS deployment_events_append_only ON deployment_events")
    op.execute("DROP FUNCTION IF EXISTS latexy_deployment_events_append_only()")
    op.drop_index("idx_deployment_events_commit_sha", table_name="deployment_events")
    op.drop_index(
        "idx_deployment_events_environment_deployed_at",
        table_name="deployment_events",
    )
    op.drop_table("deployment_events")
