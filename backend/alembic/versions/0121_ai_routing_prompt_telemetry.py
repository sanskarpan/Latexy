"""Routing fallback and prompt-version telemetry for LLM calls.

Additive-only columns on the append-only ``llm_call_attempts`` ledger and the
durable ``resume_optimization_stages`` table:

* requested provider/model and allowlisted fallback reason (so routing
  downgrades are explicit and legacy rows remain distinguishable);
* bounded prompt ID/version identifiers (no prompt text is stored);
* token counts and recorded USD cost for prompt-version performance rollups.

Existing inserts keep working because every new NOT NULL column has a safe
server default (``none`` / ``unknown``). The revision depends on the in-progress
0120 feature-voting parent without creating placeholder revisions for the
unmerged 0114-0120 chain.

Revision ID: 0121_ai_routing_prompt_telemetry
Revises: 0120_feature_voting
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0121_ai_routing_prompt_telemetry"
down_revision = "0120_feature_voting"
branch_labels = None
depends_on = None

FALLBACK_REASONS = (
    "none",
    "timeout",
    "rate_limit",
    "connection",
    "provider_error",
    "invalid_response",
    "cancelled",
    "unknown",
    "model_override",
)


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({quoted})"


def upgrade() -> None:
    op.add_column(
        "llm_call_attempts",
        sa.Column("requested_provider", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "llm_call_attempts",
        sa.Column("requested_model", sa.String(length=160), nullable=True),
    )
    op.add_column(
        "llm_call_attempts",
        sa.Column(
            "fallback_reason",
            sa.String(length=64),
            nullable=False,
            server_default="none",
        ),
    )
    op.add_column(
        "llm_call_attempts",
        sa.Column(
            "prompt_id",
            sa.String(length=64),
            nullable=False,
            server_default="unknown",
        ),
    )
    op.add_column(
        "llm_call_attempts",
        sa.Column(
            "prompt_version",
            sa.String(length=32),
            nullable=False,
            server_default="unknown",
        ),
    )
    op.add_column(
        "llm_call_attempts",
        sa.Column("input_tokens", sa.Integer(), nullable=True),
    )
    op.add_column(
        "llm_call_attempts",
        sa.Column("output_tokens", sa.Integer(), nullable=True),
    )
    op.add_column(
        "llm_call_attempts",
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=True),
    )
    op.create_check_constraint(
        "ck_llm_call_attempts_fallback_reason",
        "llm_call_attempts",
        _in_clause("fallback_reason", FALLBACK_REASONS),
    )
    op.create_index(
        "idx_llm_attempts_fallback_occurred",
        "llm_call_attempts",
        ["fallback_reason", "occurred_at"],
    )
    op.create_index(
        "idx_llm_attempts_requested_provider_occurred",
        "llm_call_attempts",
        ["requested_provider", "occurred_at"],
    )

    op.add_column(
        "resume_optimization_stages",
        sa.Column(
            "prompt_id",
            sa.String(length=64),
            nullable=False,
            server_default="unknown",
        ),
    )
    op.add_column(
        "resume_optimization_stages",
        sa.Column(
            "prompt_version",
            sa.String(length=32),
            nullable=False,
            server_default="unknown",
        ),
    )


def downgrade() -> None:
    op.drop_column("resume_optimization_stages", "prompt_version")
    op.drop_column("resume_optimization_stages", "prompt_id")

    op.drop_index(
        "idx_llm_attempts_requested_provider_occurred",
        table_name="llm_call_attempts",
    )
    op.drop_index(
        "idx_llm_attempts_fallback_occurred",
        table_name="llm_call_attempts",
    )
    op.drop_constraint(
        "ck_llm_call_attempts_fallback_reason",
        "llm_call_attempts",
        type_="check",
    )
    op.drop_column("llm_call_attempts", "cost_usd")
    op.drop_column("llm_call_attempts", "output_tokens")
    op.drop_column("llm_call_attempts", "input_tokens")
    op.drop_column("llm_call_attempts", "prompt_version")
    op.drop_column("llm_call_attempts", "prompt_id")
    op.drop_column("llm_call_attempts", "fallback_reason")
    op.drop_column("llm_call_attempts", "requested_model")
    op.drop_column("llm_call_attempts", "requested_provider")
