"""
FastAPI application main module.
"""

from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from .api.routes import _check_cors_origins_on_startup, router
from .core.config import settings
from .core.deployment_hold import deployment_traffic_held
from .core.errors import register_exception_handlers
from .core.event_bus import event_bus
from .core.logging import get_logger, setup_logging
from .core.redis import get_redis_client, redis_manager
from .core.tracing import instrument_fastapi, setup_telemetry
from .database.connection import close_db, init_db
from .middleware.csrf import SessionCookieCSRFMiddleware
from .middleware.deployment_hold import DeploymentTrafficHoldMiddleware
from .middleware.limits import BodySizeLimitMiddleware, TimeoutMiddleware
from .middleware.rate_limiting import APIKeyRateLimitMiddleware, RateLimitMiddleware
from .middleware.request_context import RequestContextMiddleware
from .middleware.security_headers import SecurityHeadersMiddleware
from .middleware.server_timing import ServerTimingMiddleware
from .middleware.surface_usage import SurfaceUsageMiddleware
from .middleware.tenant_middleware import TenantMiddleware, VerifiedTenantCORSMiddleware
from .middleware.view_as_guard import ViewAsReadOnlyMiddleware
from .services.latex_compiler import latex_compiler
from .services.latex_service import latex_service
from .services.provider_status_service import shutdown_provider_status_refresh

# Setup logging
setup_logging()
setup_telemetry("api")
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events."""
    # Validate and capture the process-local traffic hold before any backing
    # service is initialized or any request can be served.
    app.state.deployment_traffic_held = deployment_traffic_held()

    # Startup
    logger.info("Latexy Backend starting up...")

    # Initialize database connection
    try:
        await init_db()
        logger.info("Database connection initialized")
    except Exception as e:
        logger.error("Failed to initialize database", extra={"error_type": type(e).__name__})
        raise

    if not app.state.deployment_traffic_held:
        from .core.redis_authority import (
            AuthorityAdmissionBlocked,
            authority_admission_guard_required,
            require_active_authority,
        )

        if authority_admission_guard_required(settings.ENVIRONMENT, settings.DATABASE_URL):
            from .database.connection import get_async_db_session

            # A deployment cannot reopen work merely by changing its Redis
            # selector or restarting after a durable freeze. After a declared
            # spare handover, the handed-over spare is the authority.
            try:
                async with get_async_db_session() as session:
                    await require_active_authority(session)
            except Exception:
                try:
                    await close_db()
                except Exception:
                    pass
                raise AuthorityAdmissionBlocked() from None

    # Bootstrap configured, verified admin accounts only when no admin exists.
    # This is intentionally not a recurring reconcile: an explicit demotion in
    # the admin control plane must survive the next process restart.
    admin_emails = set() if app.state.deployment_traffic_held else settings.admin_email_set()
    if admin_emails:
        try:
            from sqlalchemy import text as _text

            from .database.connection import get_async_db_session
            async with get_async_db_session() as session:
                result = await session.execute(
                    _text(
                        "UPDATE users SET role = 'admin' "
                        "WHERE lower(email) = ANY(:emails) "
                        "AND email_verified IS TRUE "
                        "AND role NOT IN ('admin', 'legal') "
                        "AND NOT EXISTS (SELECT 1 FROM users WHERE role = 'admin')"
                    ),
                    {"emails": list(admin_emails)},
                )
                await session.commit()
                logger.info(
                    "Admin role bootstrap: promoted %s verified user(s) from %d configured admin email(s)",
                    result.rowcount if result.rowcount is not None else "?",
                    len(admin_emails),
                )
        except Exception as e:
            logger.error("Admin role reconcile failed (non-fatal)", extra={"error_type": type(e).__name__})

    # Validate Redis URL before connecting (OBS-004)
    if not settings.REDIS_URL or "localhost" in settings.REDIS_URL.lower():
        if settings.ENVIRONMENT in ("production", "staging"):
            logger.warning("REDIS_URL points to localhost in production environment")

    # Initialize Redis connections
    try:
        await redis_manager.init_redis()
        logger.info("Redis connections initialized")
    except Exception as e:
        logger.error("Failed to initialize Redis", extra={"error_type": type(e).__name__})
        # Redis is not critical for basic functionality, so don't raise
        logger.warning("Continuing without Redis - some features may be limited")

    # Initialize EventBusManager (WebSocket → Redis Pub/Sub bridge)
    try:
        async_redis = await get_redis_client()
        await event_bus.init(async_redis)
        logger.info("EventBusManager initialized")
    except Exception as e:
        logger.error("Failed to initialize EventBusManager", extra={"error_type": type(e).__name__})
        logger.warning("Real-time WebSocket events will not be available")

    # Check LaTeX installation
    if not latex_compiler.is_available():
        logger.warning(
            "LaTeX compilation is unavailable (mode=%s)",
            latex_compiler.capability_summary(),
        )
    else:
        logger.info(
            "LaTeX compilation available (mode=%s)",
            latex_compiler.capability_summary(),
        )

    # Ensure temp directory exists
    settings.TEMP_DIR.mkdir(exist_ok=True)
    logger.info(f"Temporary directory ready: {settings.TEMP_DIR}")

    # CONFIG-002: Warn if CORS origins include localhost in production
    _check_cors_origins_on_startup()

    yield

    # Shutdown
    logger.info("Latexy Backend shutting down...")
    await shutdown_provider_status_refresh()
    # WebSocket event and collaboration bridges own Redis Pub/Sub connections
    # and must finish their asynchronous unsubscribe/close paths while Redis
    # and the event loop are still available.
    from .services.collab_manager import collab_manager

    await latex_service.shutdown_cleanup_tasks()
    await event_bus.shutdown()
    await collab_manager.shutdown()
    await close_db()
    await redis_manager.close_redis()


# Interactive API docs are disabled in production-like environments so the
# schema/endpoints are not publicly enumerable; kept enabled in dev.
_docs_enabled = not settings.is_production_like()

# Initialize FastAPI app
app = FastAPI(
    title=settings.APP_NAME,
    description=settings.APP_DESCRIPTION,
    version=settings.APP_VERSION,
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)
# ASGITransport-based tests and some local tooling do not run lifespan hooks.
# Parse and capture the immutable process setting now as well as at startup so
# every request path sees a validated state even without a lifespan runner.
app.state.deployment_traffic_held = deployment_traffic_held()
# Keep Uvicorn's transport allocation bound above the 256 KiB collaboration
# frame contract. Individual protocols apply stricter limits in ws_routes.py
# and collab_manager.py; this is the outer-process ceiling.
WS_MAX_SIZE_BYTES = 512 * 1024
instrument_fastapi(app)
register_exception_handlers(app)

# Middleware ordering note: add_middleware() PREPENDS, so the LAST middleware
# registered is the OUTERMOST one at request time. CORSMiddleware must therefore
# be registered LAST (see below) so that it wraps every middleware that can
# short-circuit a request (429/413/504) and those error responses still carry
# access-control-* headers — otherwise the browser only sees an opaque
# "Failed to fetch". Do not move the CORS block back up here.
#
# Consequence of CORS being outermost: it answers OPTIONS preflights itself and
# short-circuits them, so preflights never reach rate limiting, tenant
# resolution or request-context. That is deliberate — a preflight touches no DB
# and carries no credentials, and browsers cache it (Access-Control-Max-Age), so
# there is nothing worth metering or tenant-scoping. The trade-off is accepted
# in exchange for real error responses (429/413/504) being readable by the
# browser.

# Compress responses. Registered FIRST, so it is the INNERMOST middleware: it
# only sees bodies produced by the router, which is what we want — short-circuit
# responses from the middlewares below (429/413/504) and the access-control-*
# headers added by CORS above stay uncompressed and untouched.
app.add_middleware(GZipMiddleware, minimum_size=settings.GZIP_MIN_SIZE)

# Baseline security headers on every response (does not affect CORS/JSON).
app.add_middleware(SecurityHeadersMiddleware)

# Reject oversized bodies (413) and time out slow requests (504).
app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.MAX_REQUEST_BODY_BYTES)
app.add_middleware(TimeoutMiddleware, timeout_seconds=settings.REQUEST_TIMEOUT_SECONDS)

if settings.RATE_LIMIT_ENABLED:
    app.add_middleware(
        RateLimitMiddleware,
        calls_per_minute=settings.RATE_LIMIT_CALLS_PER_MINUTE,
        calls_per_hour=settings.RATE_LIMIT_CALLS_PER_HOUR,
    )
    app.add_middleware(APIKeyRateLimitMiddleware)

# Resolve white-label tenant from Host / X-Tenant-Slug (Feature 85)
app.add_middleware(TenantMiddleware)
app.add_middleware(RequestContextMiddleware)
# Aggregate authenticated usage for /api/v1, the extension and TUI. Runs on
# the response path after auth dependencies set request.state.user_id, and
# writes from a fail-open background task on a fresh DB session (#2083).
app.add_middleware(SurfaceUsageMiddleware)
# Better Auth session cookies are ambient browser credentials. Keep explicit
# Bearer/API-key callers unaffected while requiring a same-origin signal for
# cookie-authenticated mutations. Registered before CORS so CORS remains the
# outermost middleware and exposes this 403 to browser clients.
app.add_middleware(SessionCookieCSRFMiddleware)

# A view-as preview token is read-only. Reject any non-read request that
# presents it before authentication or route handling can act on it.
app.add_middleware(ViewAsReadOnlyMiddleware)

# Short-circuit held traffic before request-context, rate-limit, and route
# dependency middleware. CORS is registered below and remains outside this
# middleware so browser clients can read 503s.
app.add_middleware(DeploymentTrafficHoldMiddleware)

# Report application time separately from the network/edge floor. CORS is
# registered after this middleware and remains outermost, so the header is
# present on every response including short-circuited 4xx/5xx responses.
app.add_middleware(ServerTimingMiddleware)

# Configure CORS. Registered LAST so it is the OUTERMOST middleware and every
# short-circuited response above (rate limit 429, body size 413, timeout 504)
# gets access-control-* headers.
# effective_cors_origins() strips localhost/127.0.0.1 in production-like envs so
# credentialed requests are only allowed from real deployed origins (CONFIG-002).
_cors_origins = settings.effective_cors_origins()
# allow_credentials=True must never be paired with a wildcard origin.
_allow_credentials = "*" not in _cors_origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "Idempotency-Key", "X-Request-ID", "X-Device-Fingerprint", "X-Tenant-Slug", "X-GDPR-Export-Token", "X-View-As-Token", "X-Latexy-Client", "traceparent", "tracestate"],
    # Without expose_headers the browser hides every non-CORS-safelisted response
    # header from JS, so the Retry-After on a 429 would be unreadable and the
    # header-carrying fix above pointless. X-Request-ID (set by
    # RequestContextMiddleware on every response) is exposed so clients can quote
    # it in bug reports.
    expose_headers=[
        "Retry-After",
        "X-Request-ID",
        "X-Latexy-Deployment-Hold",
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
        "RateLimit-Limit",
        "RateLimit-Remaining",
        "RateLimit-Reset",
    ],
)
# Dynamic custom domains cannot be safely expressed as a static CORS list.
# This outer layer admits only domains that passed tenant DNS verification.
app.add_middleware(VerifiedTenantCORSMiddleware)

# Include routes
app.include_router(router)

from .api.plan_catalog_routes import router as plan_catalog_router

app.include_router(plan_catalog_router)


def main():
    """Application entry point."""
    uvicorn.run(
        "app.main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=settings.DEBUG,
        log_level=settings.LOG_LEVEL.lower(),
        ws_max_size=WS_MAX_SIZE_BYTES,
    )


if __name__ == "__main__":
    main()
