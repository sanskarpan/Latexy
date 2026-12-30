"""DigiLocker India identity verification pilot (#1343).

Adds ``identity_verifications``: one private verification record per user,
linked to the anonymized ``users.id`` row. Only provider/issuer metadata, a
keyed HMAC-SHA256 digest of the DigiLocker subject and verification timestamps
are stored — never the raw provider subject, ID token, access/refresh tokens,
documents or other PII. A subject digest can verify at most one Latexy account.

Chained to ``0124_campaign_cost_reporting`` on this branch; integration
re-chains the revision if numbering changes. Additive and reversible.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0128_identity_verifications"
down_revision = "0124_campaign_cost_reporting"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "identity_verifications",
        sa.Column(
            "user_id",
            sa.UUID(as_uuid=False),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("issuer", sa.String(255), nullable=False),
        sa.Column("subject_hash", sa.CHAR(64), nullable=False),
        sa.Column(
            "assurance_level",
            sa.String(32),
            nullable=False,
            server_default="digilocker_oidc",
        ),
        sa.Column(
            "verified_at",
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
        sa.CheckConstraint(
            "length(subject_hash) = 64",
            name="ck_identity_verifications_subject_hash",
        ),
        sa.CheckConstraint(
            "length(trim(provider)) BETWEEN 1 AND 32",
            name="ck_identity_verifications_provider",
        ),
        sa.CheckConstraint(
            "length(trim(issuer)) BETWEEN 1 AND 255",
            name="ck_identity_verifications_issuer",
        ),
        sa.CheckConstraint(
            "length(trim(assurance_level)) BETWEEN 1 AND 32",
            name="ck_identity_verifications_assurance_level",
        ),
        sa.UniqueConstraint(
            "provider",
            "issuer",
            "subject_hash",
            name="uq_identity_verifications_subject",
        ),
    )


def downgrade() -> None:
    op.drop_table("identity_verifications")
