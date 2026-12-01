"""Inspectable API surface inventory for schema coverage and alias docs.

The app uses FastAPI's lazy ``_IncludedRouter`` wrappers, so ``app.routes``
alone is incomplete before a request or ``app.openapi()`` resolves them. This
module walks the effective route contexts and reports every registered
operation, including routes deliberately excluded from OpenAPI.

It powers ``scripts/generate_api_surface.py`` and the regression tests that
keep ``docs/API_SURFACE.md``, hidden-operation counts and operationIds in sync
with the code (issues #2320/#2323).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterator

try:  # FastAPI 0.12x lazy-include internals (pinned by requirements).
    from fastapi.routing import _EffectiveRouteContext, _IncludedRouter
except ImportError:  # pragma: no cover - defensive fallback for older FastAPI
    _EffectiveRouteContext = ()  # type: ignore[assignment]
    _IncludedRouter = ()  # type: ignore[assignment]


@dataclass(frozen=True)
class Operation:
    method: str
    path: str
    endpoint: str
    module: str
    include_in_schema: bool
    operation_id: str


def _iter_contexts(app: Any) -> Iterator[Any]:
    framework_paths = {"/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc"}

    def walk(branch: Any) -> Iterator[Any]:
        for context in branch.effective_candidates():
            if _IncludedRouter and isinstance(context, _IncludedRouter):
                yield from walk(context)
            else:
                yield context

    for route in app.routes:
        if _IncludedRouter and isinstance(route, _IncludedRouter):
            yield from walk(route)
        elif hasattr(route, "methods") and hasattr(route, "path"):
            # Plain FastAPI/Starlette app without lazy includes.
            if getattr(route, "path", "") not in framework_paths:
                yield route


def operations(app: Any) -> list[Operation]:
    """Return every registered HTTP operation, including hidden ones."""
    result: list[Operation] = []
    for context in _iter_contexts(app):
        methods = getattr(context, "methods", None) or set()
        endpoint = getattr(context, "endpoint", None)
        path = getattr(context, "path", None)
        if not path or not methods or endpoint is None:
            continue
        for method in sorted(method for method in methods if method != "HEAD"):
            result.append(
                Operation(
                    method=method.upper(),
                    path=path,
                    endpoint=getattr(endpoint, "__name__", ""),
                    module=getattr(endpoint, "__module__", "").rsplit(".", 1)[-1],
                    include_in_schema=bool(getattr(context, "include_in_schema", True)),
                    operation_id=getattr(context, "operation_id", "") or getattr(context, "unique_id", ""),
                )
            )
    return sorted(result, key=lambda op: (op.path, op.method))


def hidden_operations(app: Any) -> list[Operation]:
    return [op for op in operations(app) if not op.include_in_schema]


def alias_groups(app: Any) -> dict[tuple[str, str], list[Operation]]:
    """Group operations whose handler is registered at more than one path."""
    grouped: dict[tuple[str, str], list[Operation]] = defaultdict(list)
    for op in operations(app):
        grouped[(op.module, op.endpoint)].append(op)
    return {
        key: sorted(value, key=lambda op: (op.path, op.method))
        for key, value in grouped.items()
        if len({(op.method, op.path) for op in value}) > 1
    }


def duplicate_operation_ids(app: Any) -> list[str]:
    """Return operationIds shared by more than one schema-visible operation."""
    seen: dict[str, int] = defaultdict(int)
    for op in operations(app):
        if op.include_in_schema and op.operation_id:
            seen[op.operation_id] += 1
    return sorted(operation_id for operation_id, count in seen.items() if count > 1)


def render_markdown(app: Any) -> str:
    ops = operations(app)
    hidden = [op for op in ops if not op.include_in_schema]
    aliases = alias_groups(app)
    alias_operation_count = sum(len(group) for group in aliases.values())
    lines = [
        "# API surface, hidden operations and aliases",
        "",
        "Generated from the runtime FastAPI route table by",
        "`backend/scripts/generate_api_surface.py`. Do not edit by hand.",
        "",
        "Interactive `/docs`, `/redoc` and `/openapi.json` are intentionally",
        "disabled in production-like environments. This document is the canonical",
        "inventory for operations excluded from the OpenAPI schema; use the",
        "source-generated schema in non-production (`ENVIRONMENT=development`) or",
        "`app.openapi()` for the public contract.",
        "",
        "## Counts",
        "",
        f"- Registered operations (including hidden): **{len(ops)}**",
        f"- Operations excluded from OpenAPI: **{len(hidden)}**",
        f"- Schema-visible operations: **{len(ops) - len(hidden)}**",
        f"- Handlers registered at more than one path: **{len(aliases)}**",
        f"- Operations contributed by alias groups: **{alias_operation_count}**",
        f"- Duplicate schema-visible operationIds: **{len(duplicate_operation_ids(app))}**",
        "",
        "Hidden operations are either admin-only exports/maintenance actions or",
        "infrastructure probes. They remain reachable and authenticated even",
        "though they are omitted from the public client schema.",
        "",
        "## Operations excluded from OpenAPI",
        "",
        "| Method | Path | Handler |",
        "|---|---|---|",
    ]
    for op in hidden:
        lines.append(f"| `{op.method}` | `{op.path}` | `{op.endpoint}` |")
    lines.extend([
        "",
        "## Aliased handlers",
        "",
        "Alias groups are deliberate migration compatibility (for example",
        "`/subscription/*` to `/billing/dodo/subscription/*` and legacy",
        "`/admin/incidents/*` to `/admin/operations/incidents/*`). Hidden aliases",
        "share the handler and operation semantics; they are listed here so a",
        "client generator is not surprised by the additional paths.",
        "",
        "| Handler | Visible path | Aliases |",
        "|---|---|---|",
    ])
    for (module, endpoint), group in sorted(aliases.items()):
        visible = [op for op in group if op.include_in_schema]
        hidden_aliases = [op for op in group if not op.include_in_schema]
        visible_path = (
            f"`{visible[0].method} {visible[0].path}`" if visible else "*(none visible)*"
        )
        alias_paths = "<br>".join(
            f"`{op.method} {op.path}`" + ("" if op.include_in_schema else " *(hidden)*")
            for op in hidden_aliases
        ) or "*(none)*"
        lines.append(f"| `{module}.{endpoint}` | {visible_path} | {alias_paths} |")
    lines.append("")
    return "\n".join(lines)
