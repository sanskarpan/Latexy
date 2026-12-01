"""Seed the reviewed capability matrix and add explicit trial fields.

The launch matrix is defined in ``app/core/plan_capability_matrix.json``. This
revision applies its denials to every concrete SKU in the matching family while
leaving any additional administrator denial untouched. It never re-enables a
cell, so applying it to an environment with incident controls is non-destructive.

Trial display previously reused ``subscription_status`` and the provider billing
period. These nullable columns make an active/expired trial explicit without
changing the stored billing plan or any existing subscription row.
"""

from __future__ import annotations

import json
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0113_entitlement_matrix"
down_revision = "0112_analytics_cohort"
branch_labels = None
depends_on = None

_MATRIX_PATH = Path(__file__).resolve().parents[2] / "app" / "core" / "plan_capability_matrix.json"


def _matrix() -> dict:
    return json.loads(_MATRIX_PATH.read_text(encoding="utf-8"))


def upgrade() -> None:
    # Trial state is explicit and nullable; existing rows keep their current plan.
    op.add_column("users", sa.Column("trial_started_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("trial_ends_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("trial_plan", sa.String(length=50), nullable=True))
    op.add_column("users", sa.Column("trial_converted_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("idx_users_trial_ends_at", "users", ["trial_ends_at"])

    matrix = _matrix()
    families = matrix["families"]
    sku_families = matrix["sku_families"]
    conn = op.get_bind()
    keys = [
        row[0]
        for row in conn.execute(sa.text("SELECT DISTINCT feature_key FROM plan_features ORDER BY feature_key"))
    ]
    for plan_key, family in sku_families.items():
        denied = set(families[family].get("denied", ()))
        for key in keys:
            disabled = key in denied
            # Insert only a missing cell. Existing extra denials are preserved.
            conn.execute(
                sa.text(
                    "INSERT INTO plan_features (plan_family, feature_key, enabled) "
                    "VALUES (:plan, :key, :enabled) ON CONFLICT (plan_family, feature_key) DO NOTHING"
                ),
                {"plan": plan_key, "key": key, "enabled": not disabled},
            )
            if disabled:
                conn.execute(
                    sa.text(
                        "UPDATE plan_features SET enabled = false, updated_at = now() "
                        "WHERE plan_family = :plan AND feature_key = :key"
                    ),
                    {"plan": plan_key, "key": key},
                )


def downgrade() -> None:
    op.drop_index("idx_users_trial_ends_at", table_name="users")
    op.drop_column("users", "trial_converted_at")
    op.drop_column("users", "trial_plan")
    op.drop_column("users", "trial_ends_at")
    op.drop_column("users", "trial_started_at")
    # Matrix values are operator-owned after deployment. Leaving them in place
    # is safer than re-enabling controls an incident may have disabled.
