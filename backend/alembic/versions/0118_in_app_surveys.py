"""First-party in-app NPS/CSAT surveys (issue #2159).

Three additive tables support consent-gated, aggregate-only product feedback:

* ``survey_definitions`` stores bounded operator-configured prompts and
  targeting rules. No respondent identifiers live here.
* ``survey_responses`` stores one score per survey and a pseudonymous
  HMAC-SHA256 respondent key derived server-side from the account id and a
  domain-separated server secret. It never stores a raw user id, email, IP
  address, user agent, comment or free-form text. Consent is verified at write
  time against the latest first-party consent decision; only an evidence label
  and server verification timestamp are retained.
* ``survey_dismissals`` stores the same pseudonymous key with dismissal and
  optional snooze timestamps so eligibility can suppress a prompt for a
  cooldown period.

The revision is additive and reversible. Parent revisions 0114-0117 land from
separate in-progress changes; this migration declares its exact parent without
creating placeholder files for them.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0118_in_app_surveys"
down_revision = "0117_payment_billing_country"
branch_labels = None
depends_on = None

_PLAN_FAMILIES = '["free", "basic", "pro", "byok", "team"]'
_TRIGGER_EVENTS = (
    "'page_view', 'dashboard_view', 'compile_completed', "
    "'optimization_completed', 'export_completed', 'session_start', 'manual'"
)
_SURFACES = (
    "'app', 'dashboard', 'tracker', 'settings', 'templates', "
    "'billing', 'byok', 'account', 'admin'"
)


def upgrade() -> None:
    op.create_table(
        "survey_definitions",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("prompt", sa.String(length=500), nullable=False),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'draft'"),
        ),
        sa.Column(
            "target_plan_families",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "target_feature_keys",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "trigger_event",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("'page_view'"),
        ),
        sa.Column(
            "surface",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("'dashboard'"),
        ),
        sa.Column(
            "cooldown_days",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
        sa.Column(
            "display_cap",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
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
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_by",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.CheckConstraint(
            "key ~ '^[a-z][a-z0-9_-]{1,63}$'",
            name="ck_survey_definitions_key_slug",
        ),
        sa.CheckConstraint(
            "char_length(btrim(name)) BETWEEN 1 AND 120",
            name="ck_survey_definitions_name_bounded",
        ),
        sa.CheckConstraint(
            "char_length(btrim(prompt)) BETWEEN 1 AND 500",
            name="ck_survey_definitions_prompt_bounded",
        ),
        sa.CheckConstraint(
            "kind IN ('nps', 'csat')",
            name="ck_survey_definitions_kind",
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'active', 'paused', 'archived')",
            name="ck_survey_definitions_status",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(target_plan_families) = 'array' "
            "AND target_plan_families <@ '" + _PLAN_FAMILIES + "'::jsonb "
            "AND octet_length(target_plan_families::text) <= 512",
            name="ck_survey_definitions_plan_targets",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(target_feature_keys) = 'array' "
            "AND octet_length(target_feature_keys::text) <= 2048",
            name="ck_survey_definitions_feature_targets",
        ),
        sa.CheckConstraint(
            f"trigger_event IN ({_TRIGGER_EVENTS})",
            name="ck_survey_definitions_trigger_event",
        ),
        sa.CheckConstraint(
            f"surface IN ({_SURFACES})",
            name="ck_survey_definitions_surface",
        ),
        sa.CheckConstraint(
            "cooldown_days BETWEEN 0 AND 365",
            name="ck_survey_definitions_cooldown",
        ),
        sa.CheckConstraint(
            "display_cap BETWEEN 1 AND 20",
            name="ck_survey_definitions_display_cap",
        ),
        sa.CheckConstraint("version >= 1", name="ck_survey_definitions_version"),
        sa.UniqueConstraint("key", name="uq_survey_definitions_key"),
    )
    op.create_index("idx_survey_definitions_status", "survey_definitions", ["status"])
    op.create_index("idx_survey_definitions_created_at", "survey_definitions", ["created_at"])
    op.create_index("idx_survey_definitions_created_by", "survey_definitions", ["created_by"])
    op.create_index("idx_survey_definitions_updated_by", "survey_definitions", ["updated_by"])

    op.create_table(
        "survey_responses",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column(
            "survey_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("survey_definitions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("respondent_key", sa.String(length=64), nullable=False),
        sa.Column("score", sa.SmallInteger(), nullable=False),
        sa.Column("plan_family", sa.String(length=16), nullable=False),
        sa.Column("feature_key", sa.String(length=64), nullable=True),
        sa.Column("trigger_event", sa.String(length=64), nullable=False),
        sa.Column("surface", sa.String(length=64), nullable=False),
        sa.Column("consent_evidence", sa.String(length=16), nullable=False),
        sa.Column("consent_verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "char_length(respondent_key) = 64 AND respondent_key ~ '^[0-9a-f]{64}$'",
            name="ck_survey_responses_respondent_key",
        ),
        sa.CheckConstraint(
            "score BETWEEN 0 AND 10",
            name="ck_survey_responses_score",
        ),
        sa.CheckConstraint(
            "plan_family IN ('free', 'basic', 'pro', 'byok', 'team')",
            name="ck_survey_responses_plan_family",
        ),
        sa.CheckConstraint(
            "feature_key IS NULL OR feature_key ~ '^[A-Za-z0-9_.:-]{1,64}$'",
            name="ck_survey_responses_feature_key",
        ),
        sa.CheckConstraint(
            f"trigger_event IN ({_TRIGGER_EVENTS})",
            name="ck_survey_responses_trigger_event",
        ),
        sa.CheckConstraint(
            f"surface IN ({_SURFACES})",
            name="ck_survey_responses_surface",
        ),
        sa.CheckConstraint(
            "consent_evidence IN ('anonymous_id', 'session_id')",
            name="ck_survey_responses_consent_evidence",
        ),
        sa.UniqueConstraint(
            "survey_id",
            "respondent_key",
            name="uq_survey_responses_survey_respondent",
        ),
    )
    op.create_index(
        "idx_survey_responses_survey_created",
        "survey_responses",
        ["survey_id", "created_at"],
    )
    op.create_index(
        "idx_survey_responses_plan_created",
        "survey_responses",
        ["plan_family", "created_at"],
    )
    op.create_index(
        "idx_survey_responses_feature_created",
        "survey_responses",
        ["feature_key", "created_at"],
    )
    op.create_index(
        "idx_survey_responses_respondent_survey",
        "survey_responses",
        ["respondent_key", "survey_id"],
    )

    op.create_table(
        "survey_dismissals",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column(
            "survey_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("survey_definitions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("respondent_key", sa.String(length=64), nullable=False),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("snoozed_until", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "char_length(respondent_key) = 64 AND respondent_key ~ '^[0-9a-f]{64}$'",
            name="ck_survey_dismissals_respondent_key",
        ),
        sa.CheckConstraint(
            "snoozed_until IS NULL OR snoozed_until > dismissed_at",
            name="ck_survey_dismissals_snooze_after_dismiss",
        ),
        sa.UniqueConstraint(
            "survey_id",
            "respondent_key",
            name="uq_survey_dismissals_survey_respondent",
        ),
    )
    op.create_index(
        "idx_survey_dismissals_respondent_snoozed",
        "survey_dismissals",
        ["respondent_key", "snoozed_until"],
    )


def downgrade() -> None:
    op.drop_index(
        "idx_survey_dismissals_respondent_snoozed",
        table_name="survey_dismissals",
    )
    op.drop_table("survey_dismissals")
    op.drop_index(
        "idx_survey_responses_respondent_survey",
        table_name="survey_responses",
    )
    op.drop_index(
        "idx_survey_responses_feature_created",
        table_name="survey_responses",
    )
    op.drop_index(
        "idx_survey_responses_plan_created",
        table_name="survey_responses",
    )
    op.drop_index(
        "idx_survey_responses_survey_created",
        table_name="survey_responses",
    )
    op.drop_table("survey_responses")
    op.drop_index("idx_survey_definitions_updated_by", table_name="survey_definitions")
    op.drop_index("idx_survey_definitions_created_by", table_name="survey_definitions")
    op.drop_index("idx_survey_definitions_created_at", table_name="survey_definitions")
    op.drop_index("idx_survey_definitions_status", table_name="survey_definitions")
    op.drop_table("survey_definitions")
