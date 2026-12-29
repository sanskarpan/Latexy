"""Track when a tenant's branding fields were last saved (issue #2154).

The tenant branding completion checklist exposes a ``last_updated`` value, but
``tenants`` only recorded creation time. Add a nullable timestamp that is set
whenever branding-affecting fields are created or updated. Existing rows stay
NULL: no timestamp is fabricated for branding that was never recorded through
the API.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0114_tenant_branding_updated_at"
down_revision = "0113_entitlement_matrix"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column("branding_updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("tenants", "branding_updated_at")
