"""Counsel-only legal cases, scoped holds and single-use case exports (#2142).

Adds immutable ``legal_cases`` metadata and ``legal_case_exports`` issuance
records (token hashes only, never raw bundles or tokens). Extends
``gdpr_legal_holds`` in place with a case FK and user/resume/payment scope so
existing holds are migrated into the legacy case.

Branch-local chain: chains to the integration parent
``0124_campaign_cost_reporting``; integration re-chains this revision if the
numbering changes. The migration is additive and reversible.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0126_legal_cases_and_exports"
down_revision = "0124_campaign_cost_reporting"
branch_labels = None
depends_on = None

EXPORT_STATUSES = ("ready", "downloaded", "expired", "revoked", "failed")
SCOPE_TYPES = ("user", "resume", "payment")
LEGACY_CASE_NUMBER = "LEGACY-GDPR-LEGAL-HOLDS"


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def upgrade() -> None:
    op.create_table(
        "legal_cases",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("case_number", sa.String(64), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(36), nullable=False),
        sa.Column("created_by_email", sa.String(255), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(case_number)) BETWEEN 1 AND 64",
            name="ck_legal_cases_case_number",
        ),
        sa.CheckConstraint(
            "char_length(btrim(title)) BETWEEN 1 AND 200",
            name="ck_legal_cases_title",
        ),
        sa.CheckConstraint(
            "description IS NULL OR char_length(description) <= 4000",
            name="ck_legal_cases_description",
        ),
        sa.CheckConstraint(
            "created_by_email IS NULL OR char_length(created_by_email) <= 255",
            name="ck_legal_cases_created_by_email",
        ),
        sa.UniqueConstraint("case_number", name="uq_legal_cases_case_number"),
    )
    op.create_index("idx_legal_cases_created_at", "legal_cases", ["created_at"])

    op.execute(
        """
        CREATE FUNCTION latexy_legal_cases_immutable()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'legal_cases rows are immutable';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER legal_cases_immutable
        BEFORE UPDATE OR DELETE ON legal_cases
        FOR EACH ROW EXECUTE FUNCTION latexy_legal_cases_immutable();
        """
    )

    op.create_table(
        "legal_case_exports",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=False),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "case_id",
            postgresql.UUID(as_uuid=False),
            sa.ForeignKey("legal_cases.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("status", sa.String(16), nullable=False, server_default="ready"),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_by", sa.String(36), nullable=False),
        sa.Column("created_by_email", sa.String(255), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("downloaded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("downloaded_by", sa.String(36), nullable=True),
        sa.Column("downloaded_email", sa.String(255), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by", sa.String(36), nullable=True),
        sa.Column("revoked_email", sa.String(255), nullable=True),
        sa.Column("revoke_reason", sa.Text(), nullable=True),
        sa.Column("token_hash", sa.String(64), nullable=True),
        sa.Column("payload_sha256", sa.String(64), nullable=True),
        sa.Column("bundle_sha256", sa.String(64), nullable=True),
        sa.Column("size_bytes", sa.Integer(), nullable=True),
        sa.Column(
            "scope_snapshot",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "row_counts",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("failure_code", sa.String(64), nullable=True),
        sa.CheckConstraint(
            _in_clause("status", EXPORT_STATUSES),
            name="ck_legal_case_exports_status",
        ),
        sa.CheckConstraint(
            "char_length(btrim(reason)) BETWEEN 5 AND 2000",
            name="ck_legal_case_exports_reason",
        ),
        sa.CheckConstraint(
            "expires_at > created_at",
            name="ck_legal_case_exports_expiry",
        ),
        sa.CheckConstraint(
            "size_bytes IS NULL OR size_bytes >= 0",
            name="ck_legal_case_exports_size",
        ),
        sa.CheckConstraint(
            "(status = 'revoked') = (revoked_at IS NOT NULL)",
            name="ck_legal_case_exports_revoked_status",
        ),
        sa.CheckConstraint(
            "revoked_at IS NULL OR (revoked_by IS NOT NULL AND revoke_reason IS NOT NULL)",
            name="ck_legal_case_exports_revoked_fields",
        ),
        sa.CheckConstraint(
            "(status = 'downloaded') = (downloaded_at IS NOT NULL)",
            name="ck_legal_case_exports_downloaded_status",
        ),
        sa.CheckConstraint(
            "downloaded_at IS NULL OR downloaded_by IS NOT NULL",
            name="ck_legal_case_exports_downloaded_by",
        ),
        sa.CheckConstraint(
            "token_hash IS NULL OR token_hash ~ '^[0-9a-f]{64}$'",
            name="ck_legal_case_exports_token_hash",
        ),
        sa.CheckConstraint(
            "payload_sha256 IS NULL OR payload_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_legal_case_exports_payload_sha256",
        ),
        sa.CheckConstraint(
            "bundle_sha256 IS NULL OR bundle_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_legal_case_exports_bundle_sha256",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(scope_snapshot) = 'array' AND jsonb_array_length(scope_snapshot) <= 25",
            name="ck_legal_case_exports_scope_snapshot",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(row_counts) = 'object'",
            name="ck_legal_case_exports_row_counts",
        ),
    )
    op.create_index(
        "idx_legal_case_exports_case_created",
        "legal_case_exports",
        ["case_id", "created_at"],
    )
    op.create_index(
        "idx_legal_case_exports_case_status",
        "legal_case_exports",
        ["case_id", "status"],
    )
    op.create_index(
        "idx_legal_case_exports_expiry",
        "legal_case_exports",
        ["expires_at"],
    )
    op.create_index(
        "uq_legal_case_exports_token_hash",
        "legal_case_exports",
        ["token_hash"],
        unique=True,
        postgresql_where=sa.text("token_hash IS NOT NULL"),
    )
    op.execute(
        """
        CREATE FUNCTION latexy_legal_case_exports_no_delete()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'legal_case_exports rows are retained for audit';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER legal_case_exports_no_delete
        BEFORE DELETE ON legal_case_exports
        FOR EACH ROW EXECUTE FUNCTION latexy_legal_case_exports_no_delete();
        """
    )

    # Extend existing household legal holds into scoped, case-owned holds.
    op.add_column(
        "gdpr_legal_holds",
        sa.Column("case_id", postgresql.UUID(as_uuid=False), nullable=True),
    )
    op.add_column(
        "gdpr_legal_holds",
        sa.Column("scope_type", sa.String(16), nullable=True),
    )
    op.add_column(
        "gdpr_legal_holds",
        sa.Column("scope_id", postgresql.UUID(as_uuid=False), nullable=True),
    )

    op.execute(
        f"""
        INSERT INTO legal_cases (case_number, title, description, created_by)
        SELECT {LEGACY_CASE_NUMBER!r},
               'Legacy GDPR legal holds',
               'Case created by migration 0126 to own pre-existing account-wide legal holds.',
               'system'
        WHERE EXISTS (SELECT 1 FROM gdpr_legal_holds)
        ON CONFLICT (case_number) DO NOTHING
        """
    )
    op.execute(
        f"""
        UPDATE gdpr_legal_holds AS h
        SET case_id = lc.id,
            scope_type = 'user',
            scope_id = h.user_id
        FROM legal_cases AS lc
        WHERE lc.case_number = {LEGACY_CASE_NUMBER!r}
          AND h.case_id IS NULL
        """
    )
    op.alter_column("gdpr_legal_holds", "case_id", nullable=False)
    op.alter_column("gdpr_legal_holds", "scope_type", nullable=False)
    op.alter_column("gdpr_legal_holds", "scope_id", nullable=False)

    op.drop_constraint(
        "gdpr_legal_holds_user_id_fkey",
        "gdpr_legal_holds",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_gdpr_legal_holds_user_id",
        "gdpr_legal_holds",
        "users",
        ["user_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_gdpr_legal_holds_case_id",
        "gdpr_legal_holds",
        "legal_cases",
        ["case_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "ck_gdpr_legal_holds_scope_type",
        "gdpr_legal_holds",
        _in_clause("scope_type", SCOPE_TYPES),
    )
    op.drop_index(
        "uq_gdpr_legal_holds_active_user",
        table_name="gdpr_legal_holds",
    )
    op.create_index(
        "uq_gdpr_legal_holds_active_scope",
        "gdpr_legal_holds",
        ["case_id", "scope_type", "scope_id"],
        unique=True,
        postgresql_where=sa.text("active"),
    )
    op.create_index(
        "idx_gdpr_legal_holds_case_active",
        "gdpr_legal_holds",
        ["case_id", "active"],
    )
    op.create_index(
        "idx_gdpr_legal_holds_scope_active",
        "gdpr_legal_holds",
        ["scope_type", "scope_id", "active"],
    )
    op.execute(
        """
        CREATE FUNCTION latexy_gdpr_legal_holds_immutable()
        RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'gdpr_legal_holds rows are retained for audit';
            END IF;
            IF OLD.active IS NOT TRUE THEN
                RAISE EXCEPTION 'released legal hold is immutable';
            END IF;
            IF NEW.active IS TRUE THEN
                IF NEW IS DISTINCT FROM OLD THEN
                    RAISE EXCEPTION 'active legal hold may only be released';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.active IS NOT FALSE THEN
                RAISE EXCEPTION 'legal hold active flag may only change from true to false';
            END IF;
            IF NEW.user_id IS DISTINCT FROM OLD.user_id
               OR NEW.case_id IS DISTINCT FROM OLD.case_id
               OR NEW.scope_type IS DISTINCT FROM OLD.scope_type
               OR NEW.scope_id IS DISTINCT FROM OLD.scope_id
               OR NEW.reason IS DISTINCT FROM OLD.reason
               OR NEW.placed_by IS DISTINCT FROM OLD.placed_by
               OR NEW.placed_email IS DISTINCT FROM OLD.placed_email
               OR NEW.placed_at IS DISTINCT FROM OLD.placed_at
               OR OLD.released_by IS NOT NULL
               OR OLD.released_email IS NOT NULL
               OR OLD.released_at IS NOT NULL
               OR OLD.release_reason IS NOT NULL
               OR NEW.released_at IS NULL
               OR NEW.released_by IS NULL
            THEN
                RAISE EXCEPTION 'legal hold metadata is immutable; only release fields may be set';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER gdpr_legal_holds_immutable
        BEFORE UPDATE OR DELETE ON gdpr_legal_holds
        FOR EACH ROW EXECUTE FUNCTION latexy_gdpr_legal_holds_immutable();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS gdpr_legal_holds_immutable ON gdpr_legal_holds")
    op.execute("DROP FUNCTION IF EXISTS latexy_gdpr_legal_holds_immutable()")
    op.drop_index("idx_gdpr_legal_holds_scope_active", table_name="gdpr_legal_holds")
    op.drop_index("idx_gdpr_legal_holds_case_active", table_name="gdpr_legal_holds")
    op.drop_index("uq_gdpr_legal_holds_active_scope", table_name="gdpr_legal_holds")
    op.drop_constraint(
        "ck_gdpr_legal_holds_scope_type",
        "gdpr_legal_holds",
        type_="check",
    )
    op.drop_constraint(
        "fk_gdpr_legal_holds_case_id",
        "gdpr_legal_holds",
        type_="foreignkey",
    )
    op.drop_constraint(
        "fk_gdpr_legal_holds_user_id",
        "gdpr_legal_holds",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "gdpr_legal_holds_user_id_fkey",
        "gdpr_legal_holds",
        "users",
        ["user_id"],
        ["id"],
        ondelete="CASCADE",
    )
    # The old schema only allowed one active hold per user. Collapse any
    # multi-case active duplicates deterministically so downgrade succeeds.
    op.execute(
        """
        DELETE FROM gdpr_legal_holds AS h
        USING gdpr_legal_holds AS keep
        WHERE h.user_id = keep.user_id
          AND h.active AND keep.active
          AND (h.placed_at, h.id) < (keep.placed_at, keep.id)
        """
    )
    op.create_index(
        "uq_gdpr_legal_holds_active_user",
        "gdpr_legal_holds",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("active"),
    )
    op.drop_column("gdpr_legal_holds", "scope_id")
    op.drop_column("gdpr_legal_holds", "scope_type")
    op.drop_column("gdpr_legal_holds", "case_id")

    op.execute("DROP TRIGGER IF EXISTS legal_case_exports_no_delete ON legal_case_exports")
    op.execute("DROP FUNCTION IF EXISTS latexy_legal_case_exports_no_delete()")
    op.drop_index("uq_legal_case_exports_token_hash", table_name="legal_case_exports")
    op.drop_index("idx_legal_case_exports_expiry", table_name="legal_case_exports")
    op.drop_index("idx_legal_case_exports_case_status", table_name="legal_case_exports")
    op.drop_index("idx_legal_case_exports_case_created", table_name="legal_case_exports")
    op.drop_table("legal_case_exports")

    op.execute("DROP TRIGGER IF EXISTS legal_cases_immutable ON legal_cases")
    op.execute("DROP FUNCTION IF EXISTS latexy_legal_cases_immutable()")
    op.drop_index("idx_legal_cases_created_at", table_name="legal_cases")
    op.drop_table("legal_cases")
