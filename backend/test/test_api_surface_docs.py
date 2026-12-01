"""API surface documentation, hidden-operation and operationId contracts (#2323)."""

from __future__ import annotations

from pathlib import Path

from app.core.api_surface import (
    alias_groups,
    duplicate_operation_ids,
    hidden_operations,
    operations,
    render_markdown,
)
from app.main import app

_DOC = Path(__file__).resolve().parents[2] / "docs" / "API_SURFACE.md"


def _resolved_app():
    app.openapi()  # Resolve lazy included routers before walking the table.
    return app


def test_api_surface_doc_matches_runtime_route_table():
    resolved = _resolved_app()
    assert _DOC.exists(), "docs/API_SURFACE.md must be generated and committed"
    assert _DOC.read_text(encoding="utf-8") == render_markdown(resolved)


def test_hidden_operations_are_explicitly_admin_or_infrastructure():
    hidden = hidden_operations(_resolved_app())
    paths = {operation.path for operation in hidden}
    allowed = {
        "/livez",
        "/readyz",
        "/metrics",
    }
    assert paths - allowed <= {
        path for path in paths if path.startswith("/admin/")
    }, f"Unexpected hidden operations: {sorted(paths - allowed)}"
    # The audit captured 38 hidden operations; a large drift should fail loudly
    # and force the generated doc/counts to be reviewed.
    assert 30 <= len(hidden) <= 50


def test_openapi_operation_ids_are_unique():
    resolved = _resolved_app()
    assert duplicate_operation_ids(resolved) == []

    schema = resolved.openapi()
    ids = [
        operation.get("operationId")
        for path_item in schema["paths"].values()
        for operation in path_item.values()
        if isinstance(operation, dict)
    ]
    assert len(ids) == len(set(ids))


def test_alias_groups_are_documented_and_have_a_visible_canonical_path():
    resolved = _resolved_app()
    doc = _DOC.read_text(encoding="utf-8")
    aliases = alias_groups(resolved)
    assert aliases, "Expected long-standing route aliases to remain documented"
    for (module, endpoint), group in aliases.items():
        assert f"{module}.{endpoint}" in doc
        assert any(operation.include_in_schema for operation in group), (
            f"{module}.{endpoint} has no schema-visible canonical path"
        )


def test_registered_operations_are_not_empty():
    resolved = _resolved_app()
    ops = operations(resolved)
    assert len(ops) > 600
    assert any(not operation.include_in_schema for operation in ops)
