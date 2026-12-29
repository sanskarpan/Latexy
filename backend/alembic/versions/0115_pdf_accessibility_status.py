"""Persist bounded PDF accessibility/tagging status on compilation rows (#2149).

The report is a closed, allowlisted JSON object (``schema_version``, tagging /
structure-tree / PDF/UA status, normalized language, allowlisted failure code
and bounded compiler/validator identity). It contains no PDF bytes, extracted
text, LaTeX source, per-document content or user identifiers.

Storing it on ``compilations`` makes the status durable with the compile record
instead of expiring after the 40-day ``job_finalizations`` payload TTL. Rows
created before this migration stay NULL and are reported as unknown/missing
rather than being dropped or guessed. The check constraint bounds the JSONB
shape and serialized size for every writer.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0115_pdf_accessibility_status"
down_revision = "0114_tenant_branding_updated_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "compilations",
        sa.Column("pdf_accessibility", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_check_constraint(
        "ck_compilations_pdf_accessibility_bounded",
        "compilations",
        "pdf_accessibility IS NULL OR (jsonb_typeof(pdf_accessibility) = 'object' "
        "AND octet_length(pdf_accessibility::text) <= 4096)",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_compilations_pdf_accessibility_bounded",
        "compilations",
        type_="check",
    )
    op.drop_column("compilations", "pdf_accessibility")
