"""Unified outbound email ledger with provider reconciliation.

The existing ``document_email_deliveries`` table remains the durable retry
state machine for compiled-document mail. This additive table records every
outbound transactional/marketing submission that carries a provider message id
and imports provider-only messages observed through the signed Resend webhook,
so the admin ledger can be reconciled against provider delivery, bounce,
complaint and delay events.

Privacy: no recipient address, subject, body, header or provider payload is
stored. ``recipient_hash`` is a one-way digest only.

Revision ID: 0111_email_outbound_ledger
Revises: 0109_error_alerts
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0111_email_outbound_ledger"
down_revision = "0109_error_alerts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "email_outbound_messages",
        sa.Column("id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column(
            "provider",
            sa.String(length=32),
            nullable=False,
            server_default="resend",
        ),
        sa.Column("provider_message_id", sa.String(length=255), nullable=True),
        sa.Column("idempotency_key", sa.String(length=255), nullable=True),
        sa.Column(
            "stream",
            sa.String(length=24),
            nullable=False,
            server_default="transactional",
        ),
        sa.Column(
            "category",
            sa.String(length=48),
            nullable=False,
            server_default="transactional",
        ),
        sa.Column(
            "source",
            sa.String(length=16),
            nullable=False,
            server_default="local",
        ),
        sa.Column("recipient_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default="queued",
        ),
        sa.Column(
            "retryable",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("provider_status_code", sa.Integer(), nullable=True),
        sa.Column("failure_code", sa.String(length=64), nullable=True),
        sa.Column(
            "attempts",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delayed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("bounced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("complained_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.UniqueConstraint(
            "provider",
            "provider_message_id",
            name="uq_email_outbound_messages_provider_message",
        ),
        sa.UniqueConstraint(
            "provider",
            "idempotency_key",
            name="uq_email_outbound_messages_provider_idempotency",
        ),
    )
    op.create_index(
        "ix_email_outbound_messages_status_created",
        "email_outbound_messages",
        ["status", "created_at"],
    )
    op.create_index(
        "ix_email_outbound_messages_category_created",
        "email_outbound_messages",
        ["category", "created_at"],
    )

    # Backfill from the existing append-only event inbox and document-delivery
    # state machine. Without this an operator would still see a zero ledger for
    # the 30-day window that triggered the audit, even though provider events
    # were already durably ingested. The inserts are idempotent and bounded by
    # the two existing indexes.
    op.execute(
        sa.text(
            """
            WITH observed AS (
                SELECT
                    provider_message_id,
                    MAX(recipient_hash) AS recipient_hash,
                    MIN(COALESCE(occurred_at, received_at)) AS first_seen,
                    MAX(COALESCE(occurred_at, received_at)) AS last_event,
                    MAX(CASE WHEN event_type = 'email.delivered'
                             THEN COALESCE(occurred_at, received_at) END) AS delivered_event_at,
                    MAX(CASE WHEN event_type = 'email.delivery_delayed'
                             THEN COALESCE(occurred_at, received_at) END) AS delayed_event_at,
                    MAX(CASE WHEN event_type = 'email.bounced'
                             AND bounce_type IS DISTINCT FROM 'transient'
                             THEN COALESCE(occurred_at, received_at) END) AS bounced_event_at,
                    MAX(CASE WHEN event_type = 'email.complained'
                             THEN COALESCE(occurred_at, received_at) END) AS complained_event_at,
                    MAX(CASE WHEN event_type IN ('email.failed', 'email.suppressed')
                             THEN COALESCE(occurred_at, received_at) END) AS failed_event_at,
                    MAX(CASE
                        WHEN event_type = 'email.complained' THEN 5
                        WHEN event_type = 'email.bounced'
                             AND bounce_type IS DISTINCT FROM 'transient' THEN 4
                        WHEN event_type = 'email.suppressed' THEN 3
                        WHEN event_type = 'email.failed' THEN 3
                        WHEN event_type = 'email.delivered' THEN 2
                        WHEN event_type = 'email.delivery_delayed' THEN 1
                        WHEN event_type = 'email.bounced' THEN 1
                        WHEN event_type = 'email.sent' THEN 0
                        ELSE -1
                    END) AS rank,
                    MAX(CASE
                        WHEN event_type = 'email.suppressed' THEN 1 ELSE 0
                    END) AS suppressed_seen
                FROM email_delivery_events
                WHERE provider_message_id IS NOT NULL
                  AND event_type IN (
                      'email.sent', 'email.delivered', 'email.delivery_delayed',
                      'email.bounced', 'email.complained', 'email.failed',
                      'email.suppressed'
                  )
                GROUP BY provider_message_id
            )
            INSERT INTO email_outbound_messages (
                id, provider, provider_message_id, idempotency_key, stream,
                category, source, recipient_hash, status, retryable,
                provider_status_code, failure_code, attempts, accepted_at,
                delivered_at, delayed_at, bounced_at, complained_at, failed_at,
                last_event_at, created_at, updated_at
            )
            SELECT
                gen_random_uuid(), 'resend', provider_message_id, NULL, 'unknown',
                'provider_reconciled', 'provider', recipient_hash,
                CASE
                    WHEN rank = 5 THEN 'complained'
                    WHEN rank = 4 THEN 'bounced'
                    WHEN rank = 3 AND suppressed_seen = 1 THEN 'suppressed'
                    WHEN rank = 3 THEN 'failed'
                    WHEN rank = 2 THEN 'delivered'
                    WHEN rank = 1 THEN 'delayed'
                    WHEN rank = 0 THEN 'accepted'
                    ELSE 'queued'
                END,
                rank = 1,
                NULL, NULL, 1, first_seen,
                delivered_event_at, delayed_event_at, bounced_event_at,
                complained_event_at, failed_event_at,
                last_event, first_seen, now()
            FROM observed
            ON CONFLICT (provider, provider_message_id) DO NOTHING
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO email_outbound_messages (
                id, provider, provider_message_id, idempotency_key, stream,
                category, source, recipient_hash, status, retryable,
                provider_status_code, failure_code, attempts, accepted_at,
                delivered_at, delayed_at, bounced_at, complained_at, failed_at,
                last_event_at, created_at, updated_at
            )
            SELECT DISTINCT ON (provider, provider_message_id)
                gen_random_uuid(), provider, provider_message_id,
                idempotency_key, 'transactional', 'document_delivery', 'local',
                NULL,
                CASE status
                    WHEN 'accepted' THEN 'accepted'
                    WHEN 'failed' THEN 'failed'
                    ELSE 'queued'
                END,
                false, NULL, last_error, attempts, accepted_at,
                NULL, NULL, NULL, NULL, NULL,
                COALESCE(accepted_at, updated_at), created_at, updated_at
            FROM document_email_deliveries
            WHERE provider_message_id IS NOT NULL
            ORDER BY provider, provider_message_id, created_at DESC
            ON CONFLICT (provider, provider_message_id) DO NOTHING
            """
        )
    )


def downgrade() -> None:
    op.drop_index(
        "ix_email_outbound_messages_category_created",
        table_name="email_outbound_messages",
    )
    op.drop_index(
        "ix_email_outbound_messages_status_created",
        table_name="email_outbound_messages",
    )
    op.drop_table("email_outbound_messages")
