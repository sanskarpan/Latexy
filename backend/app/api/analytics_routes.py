"""
Analytics API routes for tracking and retrieving usage data.
"""

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from fastapi import Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logging import get_logger
from ..core.redis import cache_manager
from ..core.telemetry_metadata import (
    MAX_METADATA_BYTES,
    MAX_METADATA_DEPTH,
    REDACTED_METADATA_KEYS,
    payload_depth,
    redact_metadata,
    validate_metadata,
)
from ..database.connection import get_db
from ..middleware.auth_middleware import (
    get_current_user_optional,
    get_current_user_required,
    require_admin,
)
from ..middleware.capability_router import CapabilityRouter as APIRouter
from ..middleware.entitlements import require_feature
from ..services.admin_daily_metrics_service import daily_series as admin_daily_series
from ..services.analytics_service import analytics_service
from ..services.analytics_vocabulary import (
    CLIENT_EVENT_ACTIONS,
    is_allowed_client_event,
    is_allowed_feature_label,
)
from ..services.changelog_catalog import (
    CHANGELOG_EVENT_ACTIONS,
    is_allowed_changelog_entry,
)
from ..services.client_environment import country_from_request, with_server_country
from ..services.landing_conversion_service import classify_device_class

logger = get_logger(__name__)

router = APIRouter(prefix="/analytics", tags=["analytics"])

LandingPageKey = Literal[
    "home",
    "try",
    "pricing",
    "templates",
    "resources",
    "platform",
    "faq",
    "updates",
    "developer",
]
DeviceClass = Literal["mobile", "tablet", "desktop", "unknown"]
UiLocale = Literal["en", "hi", "mr", "te", "pa", "bn"]

_ADMIN_OVERVIEW_CACHE_SECONDS = 60
_admin_overview_cache: Dict[tuple[int, bool], tuple[float, Dict[str, Any]]] = {}
_admin_overview_locks: Dict[tuple[int, bool], asyncio.Lock] = {}


def reset_admin_overview_cache() -> None:
    """Test/operator seam: discard the in-process overview cache and locks."""
    _admin_overview_cache.clear()
    _admin_overview_locks.clear()


def _admin_overview_lock(cache_bucket: tuple[int, bool]) -> asyncio.Lock:
    """Return the per-query single-flight lock, creating it lazily.

    The key space is bounded by the validated query parameters (days 1..365 and
    the include_internal flag), so locks do not grow without bound.
    """
    lock = _admin_overview_locks.get(cache_bucket)
    if lock is None:
        lock = asyncio.Lock()
        _admin_overview_locks[cache_bucket] = lock
    return lock

# Limits for untrusted, client-supplied event metadata (SEC/DoS guard).
# Keep these private names as compatibility aliases for existing tests and
# operator tooling while the policy itself lives in one shared module.
_MAX_METADATA_BYTES = MAX_METADATA_BYTES
_MAX_METADATA_DEPTH = MAX_METADATA_DEPTH
_REDACTED_METADATA_KEYS = REDACTED_METADATA_KEYS
_payload_depth = payload_depth
_redact_metadata = redact_metadata


# Pydantic models for request/response
class EventTrackingRequest(BaseModel):
    event_type: str = Field(
        ...,
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9_.:-]+$",
        description="Type of event to track",
    )
    device_fingerprint: Optional[str] = Field(None, min_length=1, max_length=255, description="Device fingerprint for anonymous users")
    metadata: Optional[Dict[str, Any]] = Field(None, description="Additional event metadata")

    @field_validator("event_type")
    @classmethod
    def _validate_event_type(cls, value: str) -> str:
        """Reject actions outside the shared client vocabulary (AS-09)."""
        if not is_allowed_client_event(value):
            raise ValueError(
                f"event_type must be one of: {', '.join(sorted(CLIENT_EVENT_ACTIONS))}"
            )
        return value

    @field_validator("metadata")
    @classmethod
    def _validate_metadata(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Reject oversized / deeply-nested metadata to prevent storage DoS."""
        if value is None:
            return value
        return validate_metadata(value)

class ChangelogEventRequest(BaseModel):
    """Strict allowlisted payload for changelog view/click tracking."""

    model_config = ConfigDict(extra="forbid")

    event: Literal["view", "click"]
    entry_id: str = Field(..., min_length=1, max_length=64)
    device_fingerprint: Optional[str] = Field(None, min_length=1, max_length=255)

    @field_validator("entry_id")
    @classmethod
    def _validate_entry_id(cls, value: str) -> str:
        if not is_allowed_changelog_entry(value):
            raise ValueError("unknown changelog entry_id")
        return value

    @field_validator("device_fingerprint")
    @classmethod
    def _validate_device_fingerprint(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("device_fingerprint contains invalid characters")
        return value


class UserAnalyticsResponse(BaseModel):
    user_id: str
    period_days: int
    total_compilations: int
    successful_compilations: int
    success_rate: float
    total_optimizations: int
    avg_compilation_time: float
    feature_usage: Dict[str, int]
    daily_activity: Dict[str, int]
    most_active_day: Optional[str]

class SystemAnalyticsResponse(BaseModel):
    period_days: int
    window: Optional[Dict[str, Any]] = None
    total_users: int
    new_users: int
    total_compilations: int
    successful_compilations: int
    success_rate: float
    total_optimizations: int
    active_subscriptions: int
    total_revenue_inr: float
    chargebacks_inr: float = 0
    chargebacks_count: int = 0
    trial_users: int
    conversion_rate: float
    paid_conversions: int = 0
    comped_subscriptions: int = 0
    trial_conversions: int = 0
    eligible_trials: int = 0
    trial_conversion_rate: float = 0
    new_users_per_trial_device: float = 0
    cohort: Optional[Dict[str, Any]] = None
    definitions: Optional[Dict[str, Any]] = None
    real_time_metrics: Dict[str, Any]

class ConversionFunnelResponse(BaseModel):
    period_days: int
    window: Optional[Dict[str, Any]] = None
    funnel_steps: Dict[str, int]
    conversion_rates: Dict[str, float]
    paid_conversions: int = 0
    comped_subscriptions: int = 0
    paid_basis: str = "settled_payment"
    cohort: Optional[Dict[str, Any]] = None
    signup: Optional[Dict[str, Any]] = None
    by_provider: List[Dict[str, Any]] = Field(default_factory=list)

class UserAnalyticsTimeseriesPoint(BaseModel):
    date: str
    events: int
    compile_events: int
    optimize_events: int
    feature_events: int

class CompilationTimeseriesPoint(BaseModel):
    date: str
    total: int
    completed: int
    failed: int
    cancelled: int
    avg_latency: float

class OptimizationTimeseriesPoint(BaseModel):
    date: str
    total: int
    avg_tokens: float
    avg_ats_score: float

class FeatureSeriesPoint(BaseModel):
    feature: str
    count: int
    last_used_at: Optional[str]

class UserAnalyticsTimeseriesResponse(BaseModel):
    user_id: str
    period_days: int
    activity_series: List[UserAnalyticsTimeseriesPoint]
    compilation_series: List[CompilationTimeseriesPoint]
    optimization_series: List[OptimizationTimeseriesPoint]
    feature_series: List[FeatureSeriesPoint]
    status_distribution: Dict[str, int]

class AdminAnalyticsTimeseriesPoint(BaseModel):
    date: str
    new_users: int
    active_users: int
    compilations: int
    completed_compilations: int
    failed_compilations: int
    optimizations: int
    events: int
    chargebacks_inr: float = 0
    revenue_inr: float

class AdminFeatureUsage(BaseModel):
    feature: str
    count: int
    last_used_at: Optional[str]

class AdminRecentEvent(BaseModel):
    id: str
    action: str
    user_id: Optional[str]
    metadata: Dict[str, Any]
    created_at: Optional[str]

class AdminOperationsSummary(BaseModel):
    queued_jobs: int
    processing_jobs: int
    failed_jobs_24h: int
    completed_jobs_24h: int
    webhook_failures_24h: int
    active_users_24h: int

class AdminKpiTrendPoint(BaseModel):
    date: str
    value: float

class AdminKpiTrend(BaseModel):
    key: str
    label: str
    unit: str
    current: float
    previous: float
    absolute_delta: float
    percent_delta: Optional[float]
    baseline_zero: bool
    sparkline: List[AdminKpiTrendPoint]

class AdminAnalyticsOverviewResponse(BaseModel):
    period_days: int
    system: SystemAnalyticsResponse
    conversion_funnel: ConversionFunnelResponse
    timeseries: List[AdminAnalyticsTimeseriesPoint]
    top_features: List[AdminFeatureUsage]
    recent_events: List[AdminRecentEvent]
    operations: AdminOperationsSummary
    kpi_trends: List[AdminKpiTrend]
    metrics_freshness: Optional[Dict[str, Any]] = None
    generated_at: str

@router.post("/track", status_code=status.HTTP_201_CREATED)
async def track_event(
    request: EventTrackingRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Track a user event for analytics.

    The attributed user is derived from the authenticated session; any
    client-supplied user_id is ignored to prevent analytics spoofing.
    """
    try:
        # Get IP address and user agent from request
        ip_address = http_request.client.host if http_request.client else None
        user_agent = http_request.headers.get("user-agent")

        success = await analytics_service.track_event(
            db=db,
            event_type=request.event_type,
            user_id=user_id,
            device_fingerprint=request.device_fingerprint,
            metadata=with_server_country(request.metadata, http_request),
            ip_address=ip_address,
            user_agent=user_agent
        )

        if success:
            return {"message": "Event tracked successfully"}
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to track event"
            )

    except Exception as e:
        logger.error("Error tracking event (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )

@router.post("/track/changelog", status_code=status.HTTP_201_CREATED)
async def track_changelog_event(
    payload: ChangelogEventRequest,
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Track one consent-gated changelog view or entry-link click.

    The browser sends a strict JSON body only; query-parameter payloads are
    rejected so the optional device fingerprint never appears in access-log
    URLs. Only the allowlisted entry id and action are stored. IP address and
    user-agent are deliberately not read from the request and are persisted as
    NULL; no title, release note, URL or client metadata is accepted.
    """
    try:
        action = CHANGELOG_EVENT_ACTIONS[payload.event]
        success = await analytics_service.track_event(
            db=db,
            event_type=action,
            user_id=user_id,
            device_fingerprint=payload.device_fingerprint,
            metadata={"entry_id": payload.entry_id},
            ip_address=None,
            user_agent=None,
            resource_type="marketing",
        )
        if not success:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to track changelog event",
            )
        return {"message": "Changelog event tracked successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error tracking changelog event (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        )


@router.get(
    "/me",
    response_model=UserAnalyticsResponse,
    dependencies=[Depends(require_feature("analytics"))],
)
async def get_my_analytics(
    days: int = Query(default=30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required)
):
    """Get analytics data for the current authenticated user."""
    try:
        # user_id is an opaque auth id (UUID(as_uuid=False) column) — pass as-is.
        analytics_data = await analytics_service.get_user_analytics(
            db=db,
            user_id=user_id,
            days=days
        )

        if not analytics_data:
            return {
                "user_id": user_id,
                "period_days": days,
                "total_compilations": 0,
                "successful_compilations": 0,
                "success_rate": 0,
                "total_optimizations": 0,
                "avg_compilation_time": 0,
                "feature_usage": {},
                "daily_activity": {},
                "most_active_day": None
            }

        return UserAnalyticsResponse(**analytics_data)

    except Exception as e:
        logger.error("Error getting user analytics (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )

@router.get(
    "/me/timeseries",
    response_model=UserAnalyticsTimeseriesResponse,
    dependencies=[Depends(require_feature("analytics"))],
)
async def get_my_analytics_timeseries(
    days: int = Query(default=30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required)
):
    """Get richer timeseries analytics for the current authenticated user."""
    try:
        timeseries = await analytics_service.get_user_analytics_timeseries(
            db=db,
            user_id=user_id,
            days=days
        )

        if not timeseries:
            return {
                "user_id": user_id,
                "period_days": days,
                "activity_series": [],
                "compilation_series": [],
                "optimization_series": [],
                "feature_series": [],
                "status_distribution": {
                    "completed": 0,
                    "processing": 0,
                    "queued": 0,
                    "failed": 0,
                    "cancelled": 0,
                },
            }

        return UserAnalyticsTimeseriesResponse(**timeseries)
    except Exception as e:
        logger.error("Error getting user analytics timeseries (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )

@router.get("/user/{user_id}", response_model=UserAnalyticsResponse)
async def get_user_analytics(
    user_id: UUID,
    days: int = Query(default=30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
    admin_user: str = Depends(require_admin)
):
    """Get analytics data for a specific user."""
    try:
        analytics_data = await analytics_service.get_user_analytics(
            db=db,
            user_id=user_id,
            days=days
        )

        if not analytics_data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User analytics not found"
            )

        return UserAnalyticsResponse(**analytics_data)

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting user analytics (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )

@router.get("/system", response_model=SystemAnalyticsResponse)
async def get_system_analytics(
    days: int = Query(default=7, ge=1, le=365),
    include_internal: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    admin_user: str = Depends(require_admin)
):
    """Get system-wide analytics. Requires admin access.

    Internal/test accounts are excluded by default; ``include_internal=true``
    includes them and the payload always reports the cohort size.
    """
    try:
        analytics_data = await analytics_service.get_system_analytics(
            db=db,
            days=days,
            include_internal=include_internal,
        )

        return SystemAnalyticsResponse(**analytics_data)

    except Exception as e:
        logger.error("Error getting system analytics (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )

@router.get("/conversion-funnel", response_model=ConversionFunnelResponse)
async def get_conversion_funnel(
    days: int = Query(default=30, ge=1, le=365),
    include_internal: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    admin_user: str = Depends(require_admin)
):
    """Get conversion funnel analytics. Requires admin access."""
    try:
        funnel_data = await analytics_service.get_conversion_funnel(
            db=db,
            days=days,
            include_internal=include_internal,
        )

        return ConversionFunnelResponse(**funnel_data)

    except Exception as e:
        logger.error("Error getting conversion funnel (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )

@router.post("/track/compilation", status_code=status.HTTP_201_CREATED)
async def track_compilation(
    compilation_id: str,
    compilation_status: str = Query(..., alias="status"),
    device_fingerprint: Optional[str] = None,
    compilation_time: Optional[float] = Query(default=None, allow_inf_nan=False),
    http_request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Track compilation-specific events. Attribution comes from the session."""
    try:
        ip_address = http_request.client.host if http_request and http_request.client else None

        tracked = await analytics_service.track_compilation_event(
            db=db,
            user_id=user_id,
            device_fingerprint=device_fingerprint,
            compilation_id=compilation_id,
            status=compilation_status,
            compilation_time=compilation_time,
            ip_address=ip_address
        )

        if not tracked:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to track compilation event"
            )

        return {"message": "Compilation event tracked successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error tracking compilation event (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )

@router.post("/track/optimization", status_code=status.HTTP_201_CREATED)
async def track_optimization(
    optimization_id: str,
    provider: str,
    model: str,
    tokens_used: Optional[int] = None,
    http_request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Track optimization-specific events. Attribution comes from the session."""
    try:
        ip_address = http_request.client.host if http_request and http_request.client else None

        tracked = await analytics_service.track_optimization_event(
            db=db,
            user_id=user_id,
            optimization_id=optimization_id,
            provider=provider,
            model=model,
            tokens_used=tokens_used,
            ip_address=ip_address
        )

        if not tracked:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to track optimization event"
            )

        return {"message": "Optimization event tracked successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error tracking optimization event (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )

@router.post("/track/page-view", status_code=status.HTTP_201_CREATED)
async def track_page_view(
    page: str,
    device_fingerprint: Optional[str] = None,
    page_key: Optional[LandingPageKey] = None,
    experiment: Optional[str] = Query(None, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"),
    variant: Optional[str] = Query(None, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"),
    device_class: Optional[DeviceClass] = None,
    route: Optional[str] = Query(None, max_length=240),
    ui_locale: Optional[UiLocale] = Query(default=None),
    http_request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Track page view events. Attribution comes from the session.

    Landing callers may attach a bounded page key and experiment/variant label
    plus a device class; the server records a coarse device class when the
    browser omits one. ``route`` is an optional canonical page label for path
    analysis: query strings, fragments and opaque identifiers are re-sanitized
    server-side and never stored raw.
    """
    try:
        ip_address = http_request.client.host if http_request and http_request.client else None
        user_agent = http_request.headers.get("user-agent") if http_request else None

        tracked = await analytics_service.track_user_journey_event(
            db=db,
            event_type="page_view",
            user_id=user_id,
            device_fingerprint=device_fingerprint,
            page=page,
            page_key=page_key,
            experiment=experiment,
            variant=variant,
            device_class=device_class or classify_device_class(user_agent),
            country=country_from_request(http_request),
            route=route,
            ui_locale=ui_locale,
            ip_address=ip_address,
            user_agent=user_agent
        )

        if not tracked:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to track page view"
            )

        return {"message": "Page view tracked successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error tracking page view (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )

@router.post("/track/feature-usage", status_code=status.HTTP_201_CREATED)
async def track_feature_usage(
    feature: str,
    device_fingerprint: Optional[str] = None,
    ui_locale: Optional[UiLocale] = Query(default=None),
    http_request: Request = None,
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Track feature usage events. Attribution comes from the session.

    The feature label is validated against the server vocabulary so a caller
    cannot create unbounded top-feature rows (AS-09).
    """
    if not is_allowed_feature_label(feature):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Unknown feature label",
        )
    try:
        ip_address = http_request.client.host if http_request and http_request.client else None
        user_agent = http_request.headers.get("user-agent") if http_request else None

        tracked = await analytics_service.track_user_journey_event(
            db=db,
            event_type="feature_usage",
            user_id=user_id,
            device_fingerprint=device_fingerprint,
            feature=feature,
            country=country_from_request(http_request),
            ui_locale=ui_locale,
            ip_address=ip_address,
            user_agent=user_agent
        )

        if not tracked:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to track feature usage"
            )

        return {"message": "Feature usage tracked successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error tracking feature usage (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )

@router.get("/admin/overview", response_model=AdminAnalyticsOverviewResponse)
async def get_admin_analytics_overview(
    days: int = Query(default=30, ge=1, le=365),
    include_internal: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    admin_user: str = Depends(require_admin),
):
    """Single admin payload: KPIs, funnel, daily series, top features, events and ops.

    This is intentionally one round-trip so the Control Plane does not fan out
    into five independently-failing requests. Each section is still computed from
    the authoritative first-party database; PostHog is the replay/exploration
    layer, not the source of truth for billing or entitlements. Internal/test
    accounts are excluded unless ``include_internal`` is set; the cohort size is
    returned in the ``system.cohort`` block.
    """
    cache_bucket = (days, bool(include_internal))
    cached = _admin_overview_cache.get(cache_bucket)
    if cached is not None and time.monotonic() < cached[0]:
        return AdminAnalyticsOverviewResponse(**cached[1])

    # PERF-003: Redis cache-aside — a 60s cross-instance cache keyed only by the
    # bounded parameters. A miss or a Redis outage falls through to the DB.
    cache_key = f"analytics:admin_overview:{days}:{int(bool(include_internal))}"
    try:
        cached = await cache_manager.get(cache_key)
        if cached is not None:
            # Return the Redis value without extending its freshness locally:
            # it may already be almost 60s old, and a fresh in-process TTL would
            # serve it for another full minute.
            return AdminAnalyticsOverviewResponse(**cached)
    except Exception:
        pass  # Redis unavailable or malformed entry — fall through to the database

    try:
        # Single-flight the cold miss per query so concurrent requests (and
        # multiple admin tabs) run the expensive fan-out once and share the
        # payload instead of multiplying SQL round trips under load.
        async with _admin_overview_lock(cache_bucket):
            # A request may have refilled the cache while we waited for the lock.
            cached = _admin_overview_cache.get(cache_bucket)
            if cached is not None and time.monotonic() < cached[0]:
                return AdminAnalyticsOverviewResponse(**cached[1])

            window_now = datetime.now(timezone.utc)
            system = await analytics_service.get_system_analytics(
                db=db, days=days, include_internal=include_internal, now=window_now
            )
            funnel = await analytics_service.get_conversion_funnel(
                db=db, days=days, include_internal=include_internal, now=window_now
            )
            timeseries, metrics_freshness = await admin_daily_series(
                db=db, days=days, include_internal=include_internal, now=window_now
            )
            top_features = await analytics_service.get_admin_top_features(
                db=db, days=days, include_internal=include_internal, now=window_now
            )
            recent_events = await analytics_service.get_admin_recent_events(db=db)
            operations = await analytics_service.get_admin_operations(
                db=db, include_internal=include_internal
            )
            kpi_trends = await analytics_service.get_admin_kpi_trends(
                db=db,
                days=days,
                system=system,
                timeseries=timeseries,
                include_internal=include_internal,
                now=window_now,
            )
            response = AdminAnalyticsOverviewResponse(
                period_days=days,
                system=SystemAnalyticsResponse(**system),
                conversion_funnel=ConversionFunnelResponse(**funnel),
                timeseries=[AdminAnalyticsTimeseriesPoint(**point) for point in timeseries],
                top_features=[AdminFeatureUsage(**feature) for feature in top_features],
                recent_events=[AdminRecentEvent(**event) for event in recent_events],
                operations=AdminOperationsSummary(**operations),
                kpi_trends=[AdminKpiTrend(**trend) for trend in kpi_trends],
                metrics_freshness=metrics_freshness,
                generated_at=datetime.now().isoformat(),
            )
            payload = response.model_dump()
            _admin_overview_cache[cache_bucket] = (
                time.monotonic() + _ADMIN_OVERVIEW_CACHE_SECONDS,
                payload,
            )

        try:
            await cache_manager.set(cache_key, payload, ttl=_ADMIN_OVERVIEW_CACHE_SECONDS)
        except Exception:
            pass  # Redis unavailable — best effort
        return response
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error getting admin analytics overview (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        )


@router.get("/dashboard")
async def get_analytics_dashboard(
    days: int = Query(default=7, ge=1, le=365),
    include_internal: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    admin_user: str = Depends(require_admin)
):
    """Get comprehensive analytics dashboard data."""
    try:
        # Get all analytics data
        window_now = datetime.now(timezone.utc)
        system_analytics = await analytics_service.get_system_analytics(
            db, days, include_internal=include_internal, now=window_now
        )
        conversion_funnel = await analytics_service.get_conversion_funnel(
            db, days, include_internal=include_internal, now=window_now
        )

        return {
            "system_analytics": system_analytics,
            "conversion_funnel": conversion_funnel,
            "generated_at": datetime.now().isoformat()
        }

    except Exception as e:
        logger.error("Error getting analytics dashboard (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )
