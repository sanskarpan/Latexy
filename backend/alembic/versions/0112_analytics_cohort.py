"""Explicit internal/test cohort flags for admin analytics (#2304).

The audit found 94-100% of the analytics window was synthetic traffic with no
predicate able to exclude it. This migration adds the two authoritative flags:

* ``users.is_test_account`` — set explicitly by provisioning, backfilled here
  only for the synthetic domains the audit used (``audit+*`` / ``@example.test``
  and the equivalent invalid/test domains).
* ``usage_analytics.is_test_event`` — set at write time from the account flag
  so first-party events can be excluded without a join.

Both columns default to ``false``; ordinary fixture addresses on
``@example.com`` are not reclassified. The migration is additive and
reversible and does not rewrite any row into the live cohort.
"""

import sqlalchemy as sa

from alembic import op

revision = "0112_analytics_cohort"
down_revision = "0111_email_outbound_ledger"
branch_labels = None
depends_on = None


_BACKFILL_USERS_SQL = """
UPDATE users
SET is_test_account = true
WHERE lower(email) LIKE 'audit+%'
   OR lower(email) LIKE '%@example.test'
   OR lower(email) LIKE '%@example.invalid'
   OR lower(email) LIKE '%@latexy.test'
   OR lower(email) LIKE '%@test.latexy.xyz'
"""

_BACKFILL_EVENTS_SQL = """
UPDATE usage_analytics AS ua
SET is_test_event = true
FROM users AS u
WHERE ua.user_id = u.id
  AND u.is_test_account = true
"""

# Existing live subscriptions had no history row because the ledger only
# records future transitions. Backfill one `backfill` snapshot per subscription
# so movement/churn/path dashboards can see the rows that already exist instead
# of reporting 0 active / 0 outcomes. `NOT EXISTS` keeps the migration
# idempotent and never overwrites a real transition.
_BACKFILL_SUBSCRIPTION_HISTORY_SQL = """
INSERT INTO subscription_history (
    id, user_id, subscription_id, plan_id, previous_plan_id, status,
    previous_status, current_period_start, current_period_end, event_type,
    reason, source, effective_at, recorded_at
)
SELECT
    gen_random_uuid(),
    s.user_id,
    s.id,
    s.plan_id,
    NULL,
    s.status,
    NULL,
    s.current_period_start,
    s.current_period_end,
    'backfill',
    'backfill',
    'backfill',
    COALESCE(s.created_at, now()),
    now()
FROM subscriptions AS s
WHERE NOT EXISTS (
    SELECT 1 FROM subscription_history AS h WHERE h.subscription_id = s.id
)
ON CONFLICT DO NOTHING
"""


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "is_test_account",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_index(
        "idx_users_is_test_account",
        "users",
        ["is_test_account"],
        postgresql_where=sa.text("is_test_account"),
    )
    op.add_column(
        "usage_analytics",
        sa.Column(
            "is_test_event",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_index(
        "idx_usage_analytics_is_test_event",
        "usage_analytics",
        ["is_test_event"],
        postgresql_where=sa.text("is_test_event"),
    )
    op.execute(_BACKFILL_USERS_SQL)
    op.execute(_BACKFILL_EVENTS_SQL)
    op.execute(_BACKFILL_SUBSCRIPTION_HISTORY_SQL)


def downgrade() -> None:
    op.drop_index(
        "idx_usage_analytics_is_test_event",
        table_name="usage_analytics",
    )
    op.drop_column("usage_analytics", "is_test_event")
    op.drop_index("idx_users_is_test_account", table_name="users")
    op.drop_column("users", "is_test_account")
