"""Application-outcome signals and candidate priority signal (#1331/#1381-#1384).

Adds the additive, gated foundations for candidate-reported application outcomes
and connected-employer/ATS outcome events:

* ``employer_integrations`` stores only an ``lx_emp_`` key prefix and SHA-256
  hash (never the raw bearer key).
* ``application_outcome_events`` is an append-only event feed. Candidate events
  are explicitly sourced ``candidate``; connected integrations write ``employer``
  events with an idempotency key unique per integration.
* ``application_candidate_signals`` stores an explicit self-reported priority
  flag and an opt-in public share token. A token exists only while visible and
  is cleared permanently on revoke.
* ``application_submissions`` gains nullable provider correlation metadata:
  a bounded opaque external application id and a keyed email hash. Raw applicant
  email is never stored here.

Three admin-only runtime feature flags are seeded disabled. No existing rows are
backfilled. The migration chains to the branch-local ``0124`` parent; integration
re-chains it when migration numbering changes.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0125_application_outcome_signals"
down_revision = "0124_campaign_cost_reporting"
branch_labels = None
depends_on = None

_FLAG_KEYS = (
    "tracker_candidate_outcomes",
    "tracker_candidate_signal",
    "tracker_employer_outcomes",
)


def upgrade() -> None:
    op.create_table(
        "employer_integrations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("provider", sa.String(length=20), nullable=False),
        sa.Column("company_token", sa.String(length=64), nullable=False),
        sa.Column("key_prefix", sa.String(length=24), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "request_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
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
        sa.CheckConstraint(
            "provider IN ('greenhouse', 'lever')",
            name="ck_employer_integrations_provider",
        ),
        sa.CheckConstraint(
            "company_token ~ '^[a-z0-9][a-z0-9._-]{0,63}$'",
            name="ck_employer_integrations_company_token",
        ),
        sa.CheckConstraint(
            "length(trim(name)) BETWEEN 1 AND 120",
            name="ck_employer_integrations_name",
        ),
        sa.CheckConstraint(
            "key_prefix LIKE 'lx_emp_%' AND length(key_prefix) BETWEEN 7 AND 24",
            name="ck_employer_integrations_key_prefix",
        ),
        sa.CheckConstraint(
            "key_hash ~ '^[0-9a-f]{64}$'",
            name="ck_employer_integrations_key_hash",
        ),
        sa.CheckConstraint(
            "request_count >= 0",
            name="ck_employer_integrations_request_count",
        ),
        sa.UniqueConstraint("key_hash", name="uq_employer_integrations_key_hash"),
    )
    op.create_index(
        "idx_employer_integrations_active_provider",
        "employer_integrations",
        ["is_active", "provider"],
    )

    op.create_table(
        "application_outcome_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "application_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("job_applications.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("event", sa.String(length=32), nullable=False),
        sa.Column("reason_code", sa.String(length=32), nullable=True),
        sa.Column("note", sa.String(length=500), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "employer_integration_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("employer_integrations.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("external_event_id", sa.String(length=128), nullable=True),
        sa.CheckConstraint(
            "source IN ('candidate', 'employer')",
            name="ck_application_outcome_events_source",
        ),
        sa.CheckConstraint(
            "event IN ('interview', 'offer', 'rejected', 'withdrawn', "
            "'no_response', 'viewed', 'downloaded', 'responded')",
            name="ck_application_outcome_events_event",
        ),
        sa.CheckConstraint(
            "reason_code IS NULL OR (event = 'rejected' AND reason_code IN "
            "('qualifications', 'experience', 'timing', 'role_closed', 'other'))",
            name="ck_application_outcome_events_reason_code",
        ),
        sa.CheckConstraint(
            "note IS NULL OR (source = 'candidate' AND length(note) <= 500)",
            name="ck_application_outcome_events_note",
        ),
        sa.CheckConstraint(
            "(source = 'candidate' AND employer_integration_id IS NULL "
            "AND external_event_id IS NULL) OR "
            "(source = 'employer' AND employer_integration_id IS NOT NULL "
            "AND external_event_id IS NOT NULL AND length(external_event_id) BETWEEN 1 AND 128)",
            name="ck_application_outcome_events_source_fields",
        ),
        sa.UniqueConstraint(
            "employer_integration_id",
            "external_event_id",
            name="uq_application_outcome_events_integration_external",
        ),
    )
    op.create_index(
        "idx_application_outcome_events_app_occurred",
        "application_outcome_events",
        ["application_id", "occurred_at"],
    )
    op.create_index(
        "idx_application_outcome_events_user_source",
        "application_outcome_events",
        ["user_id", "source", "received_at"],
    )
    op.create_index(
        "idx_application_outcome_events_integration",
        "application_outcome_events",
        ["employer_integration_id", "received_at"],
    )

    op.create_table(
        "application_candidate_signals",
        sa.Column(
            "application_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("job_applications.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "priority",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "visible_to_employer",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("share_token", sa.String(length=128), nullable=True),
        sa.Column("share_token_created_at", sa.DateTime(timezone=True), nullable=True),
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
            "visible_to_employer = false OR priority = true",
            name="ck_application_candidate_signals_visible_requires_priority",
        ),
        sa.CheckConstraint(
            "(share_token IS NULL AND share_token_created_at IS NULL) OR "
            "(visible_to_employer = true AND share_token IS NOT NULL "
            "AND share_token_created_at IS NOT NULL)",
            name="ck_application_candidate_signals_token_requires_visible",
        ),
        sa.UniqueConstraint(
            "share_token",
            name="uq_application_candidate_signals_share_token",
        ),
    )
    op.create_index(
        "idx_application_candidate_signals_user",
        "application_candidate_signals",
        ["user_id"],
    )

    op.add_column(
        "application_submissions",
        sa.Column("external_application_id", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "application_submissions",
        sa.Column("applicant_email_hash", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "idx_application_submissions_external_application_id",
        "application_submissions",
        ["external_application_id"],
    )
    op.create_index(
        "idx_application_submissions_applicant_email_hash",
        "application_submissions",
        ["applicant_email_hash"],
    )

    op.execute(
        sa.text(
            "INSERT INTO feature_flags (key, enabled, label, description, updated_at) VALUES "
            "('tracker_candidate_outcomes', false, "
            "'Tracker candidate outcome reports', "
            "'Admin-only gate for candidate-reported application outcomes. Default off.', now()), "
            "('tracker_candidate_signal', false, "
            "'Tracker candidate priority signal', "
            "'Admin-only gate for self-reported candidate priority and public signal links. Default off.', now()), "
            "('tracker_employer_outcomes', false, "
            "'Tracker employer outcome signals', "
            "'Admin-only gate for connected employer/ATS outcome ingestion. Default off.', now()) "
            "ON CONFLICT (key) DO NOTHING"
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "DELETE FROM feature_flags WHERE key IN "
            "('tracker_candidate_outcomes', 'tracker_candidate_signal', 'tracker_employer_outcomes')"
        )
    )
    op.drop_index(
        "idx_application_submissions_applicant_email_hash",
        table_name="application_submissions",
    )
    op.drop_index(
        "idx_application_submissions_external_application_id",
        table_name="application_submissions",
    )
    op.drop_column("application_submissions", "applicant_email_hash")
    op.drop_column("application_submissions", "external_application_id")

    op.drop_index(
        "idx_application_candidate_signals_user",
        table_name="application_candidate_signals",
    )
    op.drop_table("application_candidate_signals")

    op.drop_index(
        "idx_application_outcome_events_integration",
        table_name="application_outcome_events",
    )
    op.drop_index(
        "idx_application_outcome_events_user_source",
        table_name="application_outcome_events",
    )
    op.drop_index(
        "idx_application_outcome_events_app_occurred",
        table_name="application_outcome_events",
    )
    op.drop_table("application_outcome_events")

    op.drop_index(
        "idx_employer_integrations_active_provider",
        table_name="employer_integrations",
    )
    op.drop_table("employer_integrations")
