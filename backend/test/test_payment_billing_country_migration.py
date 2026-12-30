"""Direct shape tests for the payments.billing_country migration (#2107).

The migration chain's parent revisions arrive from other in-flight branches, so
these tests load 0117 by path and verify its operations without requiring the
intermediate Alembic files.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa

from app.database import models


def _load_migration():
    path = Path(__file__).parents[1] / "alembic/versions/0117_payment_billing_country.py"
    spec = importlib.util.spec_from_file_location("payment_billing_country_migration", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _FakeOps:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def add_column(self, table_name, column, **kwargs):
        self.calls.append(("add_column", table_name, column, kwargs))

    def create_check_constraint(self, name, table_name, condition, **kwargs):
        self.calls.append(("create_check_constraint", name, table_name, condition, kwargs))

    def create_index(self, name, table_name, columns, **kwargs):
        self.calls.append(("create_index", name, table_name, tuple(columns), kwargs))

    def drop_index(self, name, table_name=None, **kwargs):
        self.calls.append(("drop_index", name, table_name, kwargs))

    def drop_constraint(self, name, table_name, **kwargs):
        self.calls.append(("drop_constraint", name, table_name, kwargs))

    def drop_column(self, table_name, column_name, **kwargs):
        self.calls.append(("drop_column", table_name, column_name, kwargs))


def test_migration_revision_and_shape():
    migration = _load_migration()
    assert migration.revision == "0117_payment_billing_country"
    assert migration.down_revision == "0116_release_events"
    assert migration.branch_labels is None
    assert migration.depends_on is None

    fake = _FakeOps()
    migration.op = fake
    migration.upgrade()
    add = fake.calls[0]
    assert add[0] == "add_column"
    assert add[1] == "payments"
    column = add[2]
    assert column.name == "billing_country"
    assert isinstance(column.type, sa.String)
    assert column.type.length == 2
    assert column.nullable is True
    assert add[3].get("nullable") is not True  # nullable lives on the Column

    check = fake.calls[1]
    assert check[0] == "create_check_constraint"
    assert check[1] == "ck_payments_billing_country_format"
    assert check[2] == "payments"
    assert "billing_country IS NULL" in check[3]
    assert "^[A-Z]{2}$" in check[3]

    index = fake.calls[2]
    assert index[0] == "create_index"
    assert index[1] == "ix_payments_billing_country_created_at"
    assert index[2] == "payments"
    assert index[3] == ("billing_country", "created_at")


def test_migration_downgrade_reverses_objects():
    migration = _load_migration()
    fake = _FakeOps()
    migration.op = fake
    migration.downgrade()
    assert fake.calls[0][:3] == ("drop_index", "ix_payments_billing_country_created_at", "payments")
    assert fake.calls[1][:3] == (
        "drop_constraint",
        "ck_payments_billing_country_format",
        "payments",
    )
    assert fake.calls[2][:3] == ("drop_column", "payments", "billing_country")


def test_payment_model_exposes_nullable_billing_country_and_constraint():
    table = models.Payment.__table__
    column = table.c.billing_country
    assert column.nullable is True
    assert column.type.length == 2
    assert any(
        constraint.name == "ck_payments_billing_country_format"
        for constraint in table.constraints
    )
    assert any(
        index.name == "ix_payments_billing_country_created_at"
        for index in table.indexes
    )
