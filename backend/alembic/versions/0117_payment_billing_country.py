"""Capture a normalized provider billing country on payments (#2107).

Only the provider payment billing country (ISO 3166-1 alpha-2) is stored. Legacy
payments remain NULL and are reported by the admin breakdown as an explicit
unknown bucket; no country is inferred from customer name, email or IP address.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0117_payment_billing_country"
down_revision = "0116_release_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "payments",
        sa.Column("billing_country", sa.String(length=2), nullable=True),
    )
    op.create_check_constraint(
        "ck_payments_billing_country_format",
        "payments",
        "billing_country IS NULL OR billing_country ~ '^[A-Z]{2}$'",
    )
    op.create_index(
        "ix_payments_billing_country_created_at",
        "payments",
        ["billing_country", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_payments_billing_country_created_at", table_name="payments")
    op.drop_constraint("ck_payments_billing_country_format", "payments", type_="check")
    op.drop_column("payments", "billing_country")
