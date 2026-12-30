"""Request-scoped context for aggregate surface usage accounting (#2083).

The middleware binds a small mutable accumulator for the duration of one
request. Hooks in the entitlement and developer-key services increment the
accumulator as work is authorized; the mutable object is shared across
Starlette's BaseHTTPMiddleware task boundary, so the middleware can read the
final totals after the handler returns without relying on context propagation
back out of a child task.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Literal, Optional

SurfaceName = Literal["public_api", "browser_extension", "tui"]

SURFACE_PUBLIC_API: SurfaceName = "public_api"
SURFACE_BROWSER_EXTENSION: SurfaceName = "browser_extension"
SURFACE_TUI: SurfaceName = "tui"
SURFACES: tuple[str, ...] = (
    SURFACE_PUBLIC_API,
    SURFACE_BROWSER_EXTENSION,
    SURFACE_TUI,
)
CLIENT_HEADER = "X-Latexy-Client"
CLIENT_SURFACE_ALLOWLIST: dict[str, SurfaceName] = {
    "tui": SURFACE_TUI,
    "browser_extension": SURFACE_BROWSER_EXTENSION,
}


@dataclass
class SurfaceUsageContext:
    surface: str
    quota_units: int = 0
    metered_requests: int = 0


_surface_usage_context: ContextVar[Optional[SurfaceUsageContext]] = ContextVar(
    "latexy_surface_usage_context", default=None
)


def bind_surface_usage_context(
    surface: str,
) -> tuple[Token[Optional[SurfaceUsageContext]], SurfaceUsageContext]:
    """Bind a fresh mutable accumulator for a tracked surface request."""
    context = SurfaceUsageContext(surface=surface)
    return _surface_usage_context.set(context), context


def reset_surface_usage_context(token: Token[Optional[SurfaceUsageContext]]) -> None:
    _surface_usage_context.reset(token)


def current_surface_usage_context() -> Optional[SurfaceUsageContext]:
    return _surface_usage_context.get()


def record_surface_quota_units(units: int) -> None:
    """Count quota units consumed by an allowed request on a tracked surface."""
    if units <= 0:
        return
    context = _surface_usage_context.get()
    if context is not None:
        context.quota_units += int(units)


def record_surface_metered_request(count: int = 1) -> None:
    """Count a metered authorization success on a tracked surface."""
    if count <= 0:
        return
    context = _surface_usage_context.get()
    if context is not None:
        context.metered_requests += int(count)


def reset_surface_context_for_tests() -> None:
    _surface_usage_context.set(None)


__all__ = [
    "CLIENT_HEADER",
    "CLIENT_SURFACE_ALLOWLIST",
    "SURFACE_BROWSER_EXTENSION",
    "SURFACE_PUBLIC_API",
    "SURFACE_TUI",
    "SURFACES",
    "SurfaceName",
    "SurfaceUsageContext",
    "bind_surface_usage_context",
    "current_surface_usage_context",
    "record_surface_metered_request",
    "record_surface_quota_units",
    "reset_surface_context_for_tests",
    "reset_surface_usage_context",
]
