"""Synthetic production check result persistence (issue #2120).

Additive append-only table for signed production launch smoke runs. Rows store
only allowlisted check identifiers, status, timing, and sanitized bounded
failure metadata. There is no update/delete API, and the database trigger
rejects both operations so history is retained, matching the append-only
pattern in migrations 0077 and 0116.

The revision depends on the in-progress 0121 parent chain without creating
placeholder revisions for unmerged parents.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0122_synthetic_checks"
down_revision = "0121_ai_routing_prompt_telemetry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "synthetic_check_results",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column("run_key", sa.String(length=120), nullable=False),
        sa.Column("tool", sa.String(length=64), nullable=False),
        sa.Column("environment", sa.String(length=32), nullable=False),
        sa.Column("check_key", sa.String(length=96), nullable=False),
        sa.Column("required", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column(
            "observed_at", sa.DateTime(timezone=True), nullable=False
        ),
        sa.Column("failure_code", sa.String(length=120), nullable=True),
        sa.Column("failure_summary", sa.String(length=240), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "tool IN ('production-launch-smoke')",
            name="ck_synthetic_check_results_tool",
        ),
        sa.CheckConstraint(
            "environment IN ('production')",
            name="ck_synthetic_check_results_environment",
        ),
        sa.CheckConstraint(
            "check_key ~ '^[a-z][a-z0-9._-]{1,95}$'",
            name="ck_synthetic_check_results_check_key",
        ),
        sa.CheckConstraint(
            "status IN ('passed', 'failed', 'skipped')",
            name="ck_synthetic_check_results_status",
        ),
        sa.CheckConstraint(
            "latency_ms IS NULL OR (latency_ms >= 0 AND latency_ms <= 3600000)",
            name="ck_synthetic_check_results_latency_ms",
        ),
        sa.CheckConstraint(
            "failure_code IS NULL OR (char_length(failure_code) <= 120 "
            "AND failure_code ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$')",
            name="ck_synthetic_check_results_failure_code",
        ),
        sa.CheckConstraint(
            "failure_summary IS NULL OR (char_length(btrim(failure_summary)) "
            "BETWEEN 1 AND 240 AND failure_summary !~ '[[:cntrl:]]')",
            name="ck_synthetic_check_results_failure_summary",
        ),
        sa.UniqueConstraint(
            "run_key",
            "check_key",
            name="uq_synthetic_check_results_run_check",
        ),
    )
    op.create_index(
        "idx_synthetic_check_results_check_observed",
        "synthetic_check_results",
        ["check_key", sa.text("observed_at DESC")],
    )
    op.create_index(
        "idx_synthetic_check_results_run_key",
        "synthetic_check_results",
        ["run_key"],
    )

    # Append-only at the storage layer: neither the signed ingestion path nor
    # any future endpoint may rewrite or delete recorded check history.
    op.execute(
        """
        CREATE FUNCTION latexy_synthetic_check_results_append_only()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'synthetic_check_results is append-only';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER synthetic_check_results_append_only
        BEFORE UPDATE OR DELETE ON synthetic_check_results
        FOR EACH ROW EXECUTE FUNCTION latexy_synthetic_check_results_append_only();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS synthetic_check_results_append_only "
        "ON synthetic_check_results"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS latexy_synthetic_check_results_append_only()"
    )
    op.drop_index(
        "idx_synthetic_check_results_run_key",
        table_name="synthetic_check_results",
    )
    op.drop_index(
        "idx_synthetic_check_results_check_observed",
        table_name="synthetic_check_results",
    )
    op.drop_table("synthetic_check_results")
