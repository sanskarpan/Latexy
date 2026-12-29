"""
ATS Scoring API routes for Phase 9.
"""

import asyncio
import hashlib
import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.logging import get_logger
from ..core.modal_dispatch import submit_async
from ..core.redis import get_redis_client
from ..database.connection import get_db
from ..database.models import DeepAnalysisTrial, Resume, ResumeJobMatch, User
from ..middleware.auth_middleware import get_current_user_optional, get_current_user_required
from ..middleware.capability_router import CapabilityRouter as APIRouter
from ..middleware.entitlements import require_feature, require_feature_optional
from ..middleware.rate_limiting import client_ip_id
from ..services.api_key_service import api_key_service
from ..services.admin_ats_coverage_service import record_keyword_coverage_event
from ..services.ats_locale_profiles import ATS_LOCALE_PROFILES, ATS_PASS_THRESHOLD
from ..services.ats_quick_scorer import quick_score_latex
from ..services.ats_score_dimensions import normalize_industry
from ..services.ats_scoring_service import ats_scoring_service
from ..services.ats_simulator_service import ATS_PROFILES, ats_simulator_service
from ..services.entitlement_service import entitlement_service
from ..services.industry_ats_profiles import INDUSTRY_PROFILES, detect_industry
from ..services.posthog_service import posthog_service
from ..workers.ats_worker import submit_ats_scoring, submit_deep_analyze_ats, submit_job_description_analysis
from ..workers.job_lifecycle import lifecycle_key
from .job_routes import (
    _delete_initial_redis_state,
    _mark_dispatch_accepted,
    _mark_dispatch_started,
    _new_finalization_row,
    _write_initial_redis_state,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/ats", tags=["ats-scoring"])


# ── Rate-limit constants (per-IP / global) ────────────────────────────────────
# Anonymous rule-based endpoints (quick-score, simulate, keyword-density).
_RULE_ENDPOINT_IP_LIMIT = 60  # requests
_RULE_ENDPOINT_IP_WINDOW = 60  # per 60s
# Anonymous LLM-backed deep analysis (burns the platform OpenAI key).
_ANON_DEEP_IP_LIMIT = 10  # requests per IP
_ANON_DEEP_IP_WINDOW = 3600  # per hour
_ANON_DEEP_GLOBAL_LIMIT = 500  # platform-wide requests
_ANON_DEEP_GLOBAL_WINDOW = 3600  # per hour
# Authenticated benchmark endpoint.
_BENCHMARK_LIMIT = 10  # requests per user
_BENCHMARK_WINDOW = 3600  # per hour

# Atomic fixed-window limiter: INCR then EXPIRE only on first increment.
_LUA_INCR_EXPIRE = """
local n = redis.call('INCR', KEYS[1])
if n == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return n
"""


def _rate_limit_client(http_request: Request, user_id: Optional[str] = None) -> str:
    """Spoofing-resistant bucket key for the per-route limiters.

    Authenticated callers get their own (server-verified) user bucket; everyone
    else falls back to the shared middleware peer-IP helper, which only honours
    X-Forwarded-For behind a trusted proxy (TRUST_PROXY_HEADERS). Parsing that
    header unconditionally let anyone rotate it for a fresh bucket per request.
    """
    if user_id:
        return f"user:{user_id}"
    return client_ip_id(http_request)


async def _rate_limit_ok(key: str, limit: int, window: int) -> bool:
    """
    Atomic fixed-window rate limiter. Returns True if the call is within the
    limit (allowed), False if it should be rejected. Fails open (returns True)
    when Redis is unavailable so a cache outage never blocks traffic.
    """
    try:
        r = await get_redis_client()
        count = await r.eval(_LUA_INCR_EXPIRE, 1, key, window)
        return int(count) <= limit
    except Exception:
        return True


async def _derive_user_plan(db: AsyncSession, user_id: Optional[str]) -> str:
    """
    Server-derived subscription plan used for Celery queue priority.

    NEVER trust a client-supplied plan: anonymous callers are always 'free' and
    authenticated callers get their real ``users.subscription_plan``.
    """
    if not user_id:
        return "free"
    try:
        result = await db.execute(select(User.subscription_plan).where(User.id == user_id))
        plan = result.scalar_one_or_none()
        return plan or "free"
    except Exception:
        return "free"


# Pydantic models for ATS scoring
class ATSScoreRequest(BaseModel):
    latex_content: str = Field(..., max_length=200_000, description="LaTeX resume content")
    job_description: Optional[str] = Field(None, max_length=20_000, description="Job description for keyword matching")
    industry: Optional[str] = Field(None, max_length=100, description="Industry for specialized scoring")
    industry_override: Optional[str] = Field(
        None, max_length=100, description="Override auto-detected industry profile key"
    )
    locale: Literal["global", "india", "united_states", "united_kingdom"] = "global"
    device_fingerprint: Optional[str] = Field(
        None, min_length=1, max_length=255, description="Device fingerprint for anonymous users"
    )
    async_processing: bool = Field(True, description="Whether to process asynchronously")
    metadata: Optional[Dict] = Field(None, max_length=20, description="Additional metadata")


class ATSScoreResponse(BaseModel):
    success: bool
    job_id: Optional[str] = None
    ats_score: Optional[float] = None
    category_scores: Optional[Dict[str, float]] = None
    recommendations: Optional[List[str]] = None
    warnings: Optional[List[str]] = None
    strengths: Optional[List[str]] = None
    detailed_analysis: Optional[Dict[str, Any]] = None
    processing_time: Optional[float] = None
    message: str
    timestamp: Optional[str] = None
    industry_key: Optional[str] = None
    industry_label: Optional[str] = None
    locale_key: Optional[str] = None
    locale_label: Optional[str] = None
    score_threshold: int = ATS_PASS_THRESHOLD
    calibration_statement: Optional[str] = None


class JobDescriptionAnalysisRequest(BaseModel):
    job_description: str = Field(..., max_length=20_000, description="Job description to analyze")
    async_processing: bool = Field(True, description="Whether to process asynchronously")
    metadata: Optional[Dict] = Field(None, max_length=20, description="Additional metadata")


class JobDescriptionAnalysisResponse(BaseModel):
    success: bool
    job_id: Optional[str] = None
    keywords: Optional[List[str]] = None
    requirements: Optional[List[str]] = None
    preferred_qualifications: Optional[List[str]] = None
    detected_industry: Optional[str] = None
    analysis_metrics: Optional[Dict[str, Any]] = None
    optimization_tips: Optional[List[str]] = None
    processing_time: Optional[float] = None
    message: str


class ATSRecommendationsRequest(BaseModel):
    ats_score: float = Field(..., ge=0, le=100, description="Current ATS score (0-100)")
    category_scores: Dict[str, float] = Field(..., description="Category scores")
    industry: Optional[str] = Field(None, description="Industry context")


class ATSRecommendationsResponse(BaseModel):
    success: bool
    priority_improvements: List[Dict[str, Any]]
    quick_wins: List[str]
    long_term_improvements: List[str]
    industry_specific_tips: List[str]
    estimated_score_improvement: float
    message: str


# ATS Scoring endpoints
@router.post(
    "/score",
    response_model=ATSScoreResponse,
    dependencies=[Depends(require_feature_optional("ats_score"))],
)
async def score_resume_ats(
    request: ATSScoreRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Score a resume for ATS compatibility."""
    try:
        # Per-IP rate limit (mirrors the sibling rule-based ATS endpoints) so an
        # anonymous caller cannot flood the ats Celery queue / CPU-bound scoring.
        if not await _rate_limit_ok(
            f"ratelimit:ats-rule:score:{_rate_limit_client(http_request, user_id)}",
            _RULE_ENDPOINT_IP_LIMIT,
            _RULE_ENDPOINT_IP_WINDOW,
        ):
            raise HTTPException(status_code=429, detail="Too many requests. Please slow down.")

        # Extract user information
        ip_address = http_request.client.host if http_request.client else None

        # Validate input
        if not request.latex_content.strip():
            raise HTTPException(status_code=400, detail="LaTeX content is required")

        # Add IP address to metadata
        metadata = request.metadata or {}
        metadata.update({"ip_address": ip_address, "submitted_via": "api", "endpoint": "ats_score"})

        # Validate and resolve industry override (reject unknown keys)
        if request.industry_override is not None:
            if request.industry_override not in INDUSTRY_PROFILES:
                valid_keys = list(INDUSTRY_PROFILES.keys())
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown industry_override '{request.industry_override}'. Valid keys: {valid_keys}",
                )
            # Explicit override: use it directly, skip auto-detection
            resolved_profile_key = request.industry_override
            async_profile_key: Optional[str] = request.industry_override
        elif request.job_description:
            # Auto-detect for sync path; worker will auto-detect for async path
            resolved_profile_key = detect_industry(request.job_description)
            async_profile_key = None  # worker detects from JD
        else:
            resolved_profile_key = "generic"
            async_profile_key = None

        effective_industry = request.industry
        if not await entitlement_service.has_feature("d19", user=user_id):
            effective_industry = "generic"
            resolved_profile_key = async_profile_key = "generic"

        if request.async_processing:
            # Generate job_id here (submission helper requires it as positional arg)
            job_id = str(uuid.uuid4())
            # Queue priority must be derived server-side, never from the client body.
            user_plan = await _derive_user_plan(db, user_id)
            finalization_record = _new_finalization_row(
                job_id,
                "ats_scoring",
                user_id,
                metadata,
            )
            db.add(finalization_record)
            await db.commit()
            dispatch_attempted = False
            try:
                await _write_initial_redis_state(job_id, "ats_scoring", user_id, 15)
                await _mark_dispatch_started(job_id)
                dispatch_attempted = True
            except Exception as state_exc:
                await _delete_initial_redis_state(job_id, user_id)
                await db.delete(finalization_record)
                await db.commit()
                logger.error(f"Redis state write failed for ATS job {job_id}: {state_exc}")
                raise HTTPException(
                    status_code=503,
                    detail="ATS job service temporarily unavailable. Please try again.",
                )
            try:
                await submit_async(
                    submit_ats_scoring,
                    latex_content=request.latex_content,
                    job_id=job_id,
                    job_description=request.job_description,
                    industry=effective_industry,
                    industry_profile_key=async_profile_key,
                    locale_key=request.locale,
                    user_id=user_id,
                    user_plan=user_plan,
                    device_fingerprint=request.device_fingerprint,
                    metadata=metadata,
                )
                await _mark_dispatch_accepted(job_id)
            except Exception as dispatch_exc:
                if not dispatch_attempted:
                    await _delete_initial_redis_state(job_id, user_id)
                    await db.delete(finalization_record)
                    await db.commit()
                else:
                    # The broker call was attempted; preserve the lifecycle
                    # and durable intent even if its client raised or the
                    # acknowledgement was lost. Cleanup will fence it after
                    # the bounded dispatch deadline.
                    logger.error(
                        "Ambiguous ATS dispatch for job %s; preserving lifecycle",
                        job_id,
                        extra={"error_type": type(dispatch_exc).__name__},
                    )
                    return ATSScoreResponse(
                        success=True,
                        job_id=job_id,
                        message="ATS scoring job submitted successfully. Use the job ID to check status and results.",
                    )
                logger.error(f"Failed to dispatch ATS job {job_id}: {dispatch_exc}")
                raise HTTPException(
                    status_code=503,
                    detail="ATS job service temporarily unavailable. Please try again.",
                )

            return ATSScoreResponse(
                success=True,
                job_id=job_id,
                message="ATS scoring job submitted successfully. Use the job ID to check status and results.",
            )
        else:
            # Process synchronously (for testing or immediate results)
            start_time = asyncio.get_event_loop().time()

            result = await ats_scoring_service.score_resume(
                latex_content=request.latex_content,
                job_description=request.job_description,
                industry=effective_industry,
                industry_profile_key=resolved_profile_key,
                locale_key=request.locale,
            )

            processing_time = asyncio.get_event_loop().time() - start_time

            try:
                coverage_industry = normalize_industry(getattr(result, "industry_key", None))
                keyword_details: Dict[str, Any] = {}
                detailed = getattr(result, "detailed_analysis", None)
                if isinstance(detailed, dict):
                    keyword_analysis = detailed.get("keyword_analysis")
                    if isinstance(keyword_analysis, dict):
                        raw_details = keyword_analysis.get("details")
                        if isinstance(raw_details, dict):
                            keyword_details = raw_details
                calibrated_hits = keyword_details.get("calibrated_hits")
                keyword_total = (
                    len(INDUSTRY_PROFILES.get(coverage_industry, {}).get("keywords") or {})
                    if coverage_industry in INDUSTRY_PROFILES
                    else 0
                )
                keyword_hits = (
                    min(len(calibrated_hits), keyword_total)
                    if isinstance(calibrated_hits, list)
                    else 0
                )
                await record_keyword_coverage_event(
                    db,
                    user_id=str(user_id) if user_id else None,
                    industry=coverage_industry,
                    profile=None,
                    keyword_hits=keyword_hits,
                    keyword_total=keyword_total,
                    has_job_description=bool(
                        request.job_description and request.job_description.strip()
                    ),
                    source="ats_score",
                )
            except Exception as coverage_exc:
                logger.warning(
                    "ATS keyword coverage instrumentation failed (%s)",
                    type(coverage_exc).__name__,
                )

            posthog_service.capture_event(
                user_id=str(user_id) if user_id else None,
                event_type="ats_score",
                metadata={
                    "ats_score": round(float(result.overall_score), 2),
                    "industry": result.industry_key,
                    "locale": result.locale_key,
                    "surface": "ats",
                },
            )

            return ATSScoreResponse(
                success=True,
                ats_score=result.overall_score,
                category_scores=result.category_scores,
                recommendations=result.recommendations,
                warnings=result.warnings,
                strengths=result.strengths,
                detailed_analysis=result.detailed_analysis,
                processing_time=processing_time,
                message=f"ATS scoring completed: {result.overall_score:.1f}/100",
                timestamp=result.timestamp,
                industry_key=result.industry_key,
                industry_label=result.industry_label,
                locale_key=result.locale_key,
                locale_label=result.locale_label,
                score_threshold=result.score_threshold,
                calibration_statement=result.calibration_statement,
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("ATS scoring endpoint failed", extra={"error_type": type(e).__name__})
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/analyze-job-description", response_model=JobDescriptionAnalysisResponse)
async def analyze_job_description_ats(
    request: JobDescriptionAnalysisRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Analyze job description for ATS optimization insights."""
    try:
        # Per-IP rate limit (mirrors the sibling rule-based ATS endpoints).
        if not await _rate_limit_ok(
            f"ratelimit:ats-rule:analyze-jd:{_rate_limit_client(http_request, user_id)}",
            _RULE_ENDPOINT_IP_LIMIT,
            _RULE_ENDPOINT_IP_WINDOW,
        ):
            raise HTTPException(status_code=429, detail="Too many requests. Please slow down.")

        # Extract user information
        ip_address = http_request.client.host if http_request.client else None

        # Validate input
        if not request.job_description.strip():
            raise HTTPException(status_code=400, detail="Job description is required")

        # Add IP address to metadata
        metadata = request.metadata or {}
        metadata.update({"ip_address": ip_address, "submitted_via": "api", "endpoint": "analyze_job_description"})

        if request.async_processing:
            # Generate job_id here (submission helper requires it as positional arg)
            job_id = str(uuid.uuid4())
            # Queue priority must be derived server-side, never from the client body.
            user_plan = await _derive_user_plan(db, user_id)
            finalization_record = _new_finalization_row(
                job_id,
                "job_description_analysis",
                user_id,
                metadata,
            )
            db.add(finalization_record)
            await db.commit()
            dispatch_attempted = False
            try:
                await _write_initial_redis_state(job_id, "job_description_analysis", user_id, 15)
                await _mark_dispatch_started(job_id)
                dispatch_attempted = True
            except Exception as state_exc:
                await _delete_initial_redis_state(job_id, user_id)
                await db.delete(finalization_record)
                await db.commit()
                logger.error(f"Redis state write failed for ATS job {job_id}: {state_exc}")
                raise HTTPException(
                    status_code=503,
                    detail="ATS job service temporarily unavailable. Please try again.",
                )
            try:
                await submit_async(
                    submit_job_description_analysis,
                    job_description=request.job_description,
                    job_id=job_id,
                    user_id=user_id,
                    user_plan=user_plan,
                    metadata=metadata,
                )
                await _mark_dispatch_accepted(job_id)
            except Exception as dispatch_exc:
                if not dispatch_attempted:
                    await _delete_initial_redis_state(job_id, user_id)
                    await db.delete(finalization_record)
                    await db.commit()
                else:
                    # The broker call was attempted; preserve the lifecycle
                    # and durable intent when its acknowledgement is lost.
                    # Cleanup can fence the reservation after the bounded
                    # dispatch deadline, and the caller can safely retry by
                    # polling the returned job id.
                    logger.error(
                        "Ambiguous ATS JD dispatch for job %s; preserving lifecycle",
                        job_id,
                        extra={"error_type": type(dispatch_exc).__name__},
                    )
                    return JobDescriptionAnalysisResponse(
                        success=True,
                        job_id=job_id,
                        message="Job description analysis submitted successfully. Use the job ID to check status and results.",
                    )
                logger.error(f"Failed to dispatch ATS job {job_id}: {dispatch_exc}")
                raise HTTPException(
                    status_code=503,
                    detail="ATS job service temporarily unavailable. Please try again.",
                )

            return JobDescriptionAnalysisResponse(
                success=True,
                job_id=job_id,
                message="Job description analysis submitted successfully. Use the job ID to check status and results.",
            )
        else:
            # Process synchronously
            start_time = asyncio.get_event_loop().time()

            # Extract keywords from job description
            keywords = ats_scoring_service._extract_keywords_from_job_description(request.job_description)

            # Basic analysis (simplified for sync processing)
            words = request.job_description.split()
            sentences = request.job_description.split(".")

            processing_time = asyncio.get_event_loop().time() - start_time

            return JobDescriptionAnalysisResponse(
                success=True,
                keywords=keywords[:15],
                requirements=["Analysis requires async processing for detailed results"],
                preferred_qualifications=[],
                detected_industry="general",
                analysis_metrics={
                    "word_count": len(words),
                    "sentence_count": len(sentences),
                    "keyword_count": len(keywords),
                },
                optimization_tips=[
                    "Include identified keywords naturally in your resume",
                    "Use similar language and terminology as the job posting",
                    "Address key requirements explicitly",
                ],
                processing_time=processing_time,
                message="Basic job description analysis completed. Use async processing for detailed analysis.",
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Job description analysis endpoint failed", extra={"error_type": type(e).__name__})
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/recommendations", response_model=ATSRecommendationsResponse)
async def get_ats_recommendations(request: ATSRecommendationsRequest):
    """Get personalized ATS improvement recommendations."""
    try:
        # Analyze current scores and generate recommendations
        priority_improvements = []
        quick_wins = []
        long_term_improvements = []
        industry_specific_tips = []

        # Prioritize improvements based on category scores
        for category, score in request.category_scores.items():
            if score < 50:
                priority_improvements.append(
                    {
                        "category": category,
                        "current_score": score,
                        "priority": "high",
                        "potential_improvement": 100 - score,
                        "recommended_actions": _get_category_recommendations(category, score),
                    }
                )
            elif score < 70:
                priority_improvements.append(
                    {
                        "category": category,
                        "current_score": score,
                        "priority": "medium",
                        "potential_improvement": 100 - score,
                        "recommended_actions": _get_category_recommendations(category, score),
                    }
                )

        # Generate quick wins (easy improvements)
        if request.category_scores.get("formatting", 100) < 80:
            quick_wins.extend(
                [
                    "Remove complex tables and graphics",
                    "Use standard fonts (Arial, Helvetica, Calibri)",
                    "Ensure consistent formatting throughout",
                ]
            )

        if request.category_scores.get("keywords", 100) < 70:
            quick_wins.extend(
                [
                    "Include more action verbs (achieved, managed, developed)",
                    "Add quantifiable achievements with numbers",
                    "Include relevant technical skills",
                ]
            )

        # Generate long-term improvements
        if request.category_scores.get("content", 100) < 60:
            long_term_improvements.extend(
                [
                    "Restructure experience section for better impact",
                    "Develop stronger achievement statements",
                    "Align content more closely with target roles",
                ]
            )

        if request.category_scores.get("structure", 100) < 70:
            long_term_improvements.extend(
                [
                    "Reorganize resume sections for better flow",
                    "Add missing sections (summary, skills)",
                    "Improve section headers and organization",
                ]
            )

        # Industry-specific tips
        if request.industry:
            industry_tips = {
                "technology": [
                    "Highlight programming languages and frameworks",
                    "Include GitHub or portfolio links",
                    "Mention agile/scrum experience",
                    "Quantify technical achievements",
                ],
                "finance": [
                    "Include financial modeling experience",
                    "Mention regulatory compliance knowledge",
                    "Highlight analytical and quantitative skills",
                    "Include relevant certifications (CFA, FRM)",
                ],
                "marketing": [
                    "Highlight campaign performance metrics",
                    "Include digital marketing tools experience",
                    "Mention brand management achievements",
                    "Show ROI and conversion improvements",
                ],
                "healthcare": [
                    "Include patient care experience",
                    "Mention clinical skills and certifications",
                    "Highlight compliance and safety knowledge",
                    "Include continuing education",
                ],
            }
            industry_specific_tips = industry_tips.get(request.industry, [])

        # Estimate potential score improvement
        current_score = request.ats_score
        max_improvement = min(30, 100 - current_score)  # Cap at 30 points improvement
        estimated_improvement = max_improvement * 0.7  # Conservative estimate

        return ATSRecommendationsResponse(
            success=True,
            priority_improvements=priority_improvements,
            quick_wins=quick_wins[:5],  # Top 5 quick wins
            long_term_improvements=long_term_improvements[:5],  # Top 5 long-term
            industry_specific_tips=industry_specific_tips[:5],  # Top 5 industry tips
            estimated_score_improvement=estimated_improvement,
            message=f"Generated {len(priority_improvements)} priority improvements and {len(quick_wins)} quick wins",
        )

    except Exception as e:
        logger.error("ATS recommendations generation failed", extra={"error_type": type(e).__name__})
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/industry-keywords/{industry}")
async def get_industry_keywords(industry: str):
    """Get relevant keywords for a specific industry."""
    try:
        # Get industry keywords from the scoring service
        industry_keywords = ats_scoring_service.industry_keywords.get(industry.lower(), [])

        if not industry_keywords:
            raise HTTPException(status_code=404, detail=f"Industry '{industry}' not found")

        return {
            "success": True,
            "industry": industry,
            "keywords": industry_keywords,
            "count": len(industry_keywords),
            "message": f"Retrieved {len(industry_keywords)} keywords for {industry} industry",
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Industry keyword lookup failed", extra={"error_type": type(e).__name__})
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/supported-industries")
async def get_supported_industries():
    """Get list of supported industries for ATS scoring."""
    try:
        from ..services.industry_ats_profiles import INDUSTRY_PROFILES

        industries = [{"key": key, "label": profile["label"]} for key, profile in INDUSTRY_PROFILES.items()]

        return {
            "success": True,
            "industries": industries,
            "count": len(industries),
            "message": f"Retrieved {len(industries)} supported industries",
        }

    except Exception as e:
        logger.error("Supported industry lookup failed", extra={"error_type": type(e).__name__})
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/industry-profiles")
async def get_industry_profiles():
    """Get all available industry calibration profiles."""
    profiles = [{"key": key, "label": profile["label"]} for key, profile in INDUSTRY_PROFILES.items()]
    return {"success": True, "profiles": profiles}


@router.get("/locale-profiles")
async def get_locale_profiles():
    """Publish country overlays and the meaning of Latexy's good-score threshold."""
    return {
        "success": True,
        "threshold": ATS_PASS_THRESHOLD,
        "profiles": [
            {
                "key": key,
                "label": profile["label"],
                "calibration": profile["calibration"],
            }
            for key, profile in ATS_LOCALE_PROFILES.items()
        ],
    }


# ── Quick Score (lightweight, no auth, no DB) ────────────────────────────


class QuickScoreRequest(BaseModel):
    latex_content: str = Field(..., max_length=200_000)
    job_description: Optional[str] = Field(None, max_length=10_000)


class QuickScoreResponse(BaseModel):
    score: int
    grade: str
    sections_found: List[str]
    missing_sections: List[str]
    keyword_match_percent: Optional[float]


@router.post(
    "/quick-score",
    response_model=QuickScoreResponse,
    dependencies=[Depends(require_feature_optional("ats_score"))],
)
async def quick_score_ats(request: QuickScoreRequest, http_request: Request):
    """
    Lightweight ATS quick-score — pure Python, no LLM, no DB writes.
    Returns score 0-100 with grade and section analysis.
    No auth required (works for /try anonymous users).
    """
    if not await _rate_limit_ok(
        f"ratelimit:ats-rule:quick-score:{_rate_limit_client(http_request)}",
        _RULE_ENDPOINT_IP_LIMIT,
        _RULE_ENDPOINT_IP_WINDOW,
    ):
        raise HTTPException(status_code=429, detail="Too many requests. Please slow down.")

    if not request.latex_content.strip():
        raise HTTPException(status_code=400, detail="LaTeX content is required")

    result = quick_score_latex(request.latex_content, request.job_description)
    return QuickScoreResponse(
        score=result.score,
        grade=result.grade,
        sections_found=result.sections_found,
        missing_sections=result.missing_sections,
        keyword_match_percent=result.keyword_match_percent,
    )


_JOB_TTL = 86400


class DeepAnalyzeRequest(BaseModel):
    latex_content: str = Field(..., min_length=1, max_length=200_000)
    job_description: Optional[str] = Field(None, max_length=20_000)
    device_fingerprint: Optional[str] = Field(None, min_length=1, max_length=255)
    industry_override: Optional[str] = Field(None, max_length=100)


class DeepAnalyzeResponse(BaseModel):
    success: bool
    job_id: Optional[str] = None
    uses_remaining: Optional[int] = None  # None = unlimited (auth user)
    message: str


class SemanticMatchRequest(BaseModel):
    job_description: str = Field(..., min_length=50, max_length=20_000)
    resume_ids: Optional[List[str]] = Field(None, min_length=1, max_length=20)

    @field_validator("resume_ids")
    @classmethod
    def validate_resume_ids(cls, values: Optional[List[str]]) -> Optional[List[str]]:
        if values is None:
            return None
        for value in values:
            try:
                uuid.UUID(value)
            except (TypeError, ValueError, AttributeError):
                raise ValueError("Every resume_id must be a valid UUID")
        return values


class SemanticMatchResultItem(BaseModel):
    resume_id: str
    resume_title: str
    similarity_score: Optional[float]
    matched_keywords: List[str]
    missing_keywords: List[str]
    semantic_gaps: Dict[str, Any]
    note: Optional[str] = None


class SemanticMatchResponse(BaseModel):
    success: bool
    results: List[SemanticMatchResultItem]
    message: str


async def _write_deep_analysis_redis_state(
    job_id: str,
    user_id: Optional[str],
) -> None:
    """Write initial queued state for a deep analysis job."""
    r = await get_redis_client()
    state = {
        "status": "queued",
        "stage": "",
        "percent": 0,
        "last_updated": time.time(),
    }
    await r.set(f"latexy:job:{job_id}:state", json.dumps(state), ex=_JOB_TTL)
    meta = {
        "job_id": job_id,
        "user_id": user_id,
        "job_type": "ats_deep",
        "submitted_at": time.time(),
    }
    await r.set(f"latexy:job:{job_id}:meta", json.dumps(meta), ex=_JOB_TTL)

    event_id = str(uuid.uuid4())
    seq_key = f"latexy:job:{job_id}:seq"
    seq = await r.incr(seq_key)
    await r.expire(seq_key, _JOB_TTL)
    event = {
        "event_id": event_id,
        "job_id": job_id,
        "timestamp": time.time(),
        "sequence": seq,
        "type": "job.queued",
        "job_type": "ats_deep",
        "user_id": user_id,
        "estimated_seconds": 15,
    }
    payload_json = json.dumps(event)
    stream_key = f"latexy:stream:{job_id}"
    await r.xadd(
        stream_key,
        {"payload": payload_json, "type": "job.queued", "sequence": str(seq), "event_id": event_id},
        maxlen=10000,
        approximate=True,
    )
    await r.expire(stream_key, _JOB_TTL)
    await r.publish(f"latexy:events:{job_id}", json.dumps({"type": "event", "event": event}))


@router.post(
    "/deep-analyze",
    response_model=DeepAnalyzeResponse,
    dependencies=[Depends(require_feature_optional("ats_deep"))],
)
async def deep_analyze_resume(
    request: DeepAnalyzeRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db),
    user_id: Optional[str] = Depends(get_current_user_optional),
):
    """Submit a deep LLM-powered section analysis job (gpt-4o-mini JSON mode)."""
    if not request.latex_content.strip():
        raise HTTPException(status_code=400, detail="LaTeX content is required")
    if len(request.latex_content.strip()) < 50:
        raise HTTPException(status_code=422, detail="LaTeX content too short (minimum 50 characters)")

    uses_remaining: Optional[int] = None

    if user_id is None:
        # Anonymous callers drive spend on the platform OpenAI key. Enforce an
        # IP-based + global rate limit independent of the trial feature flag and
        # of the attacker-controlled device_fingerprint, so rotating fingerprints
        # cannot bypass it.
        client_bucket = _rate_limit_client(http_request)
        if not await _rate_limit_ok(
            f"ratelimit:deepanalyze:ip:{client_bucket}", _ANON_DEEP_IP_LIMIT, _ANON_DEEP_IP_WINDOW
        ):
            raise HTTPException(
                status_code=429,
                detail="Too many anonymous deep-analysis requests. Please sign in for higher limits.",
            )
        if not await _rate_limit_ok("ratelimit:deepanalyze:global", _ANON_DEEP_GLOBAL_LIMIT, _ANON_DEEP_GLOBAL_WINDOW):
            raise HTTPException(
                status_code=429,
                detail="Deep analysis is temporarily at capacity. Please try again later.",
            )

        # Anonymous — check deep_analysis_trial feature flag next
        from ..services.feature_flag_service import feature_flag_service

        deep_trial_enabled = await feature_flag_service.get_flag("deep_analysis_trial", db)

        if not deep_trial_enabled:
            # Flag disabled — unlimited deep analysis for all
            uses_remaining = None
        else:
            # Enforce 2-use trial via device_fingerprint
            if not request.device_fingerprint:
                raise HTTPException(
                    status_code=401, detail="device_fingerprint is required for anonymous deep analysis"
                )
            # Load or create trial record atomically with row lock
            from sqlalchemy.exc import IntegrityError

            result = await db.execute(
                select(DeepAnalysisTrial)
                .where(DeepAnalysisTrial.device_fingerprint == request.device_fingerprint)
                .with_for_update()
            )
            trial = result.scalar_one_or_none()
            if trial is None:
                try:
                    trial = DeepAnalysisTrial(
                        device_fingerprint=request.device_fingerprint,
                        usage_count=0,
                    )
                    db.add(trial)
                    await db.flush()
                except IntegrityError:
                    # Concurrent request created the row — reload with lock
                    await db.rollback()
                    result = await db.execute(
                        select(DeepAnalysisTrial)
                        .where(DeepAnalysisTrial.device_fingerprint == request.device_fingerprint)
                        .with_for_update()
                    )
                    trial = result.scalar_one()

            if trial.usage_count >= settings.DEEP_ANALYSIS_TRIAL_LIMIT:
                raise HTTPException(
                    status_code=402,
                    detail=f"Trial limit reached ({settings.DEEP_ANALYSIS_TRIAL_LIMIT} free deep analyses). Sign in for unlimited access.",
                )
            uses_remaining = settings.DEEP_ANALYSIS_TRIAL_LIMIT - trial.usage_count - 1

    # Look up BYOK OpenAI key if user is authenticated
    api_key: Optional[str] = None
    if user_id:
        try:
            api_key = await api_key_service.get_user_provider(db, user_id, "openai")
        except HTTPException:
            raise
        except Exception:
            pass  # Fall back to platform key

    # Allocate the identifier before any metered operation.  The same id is
    # carried by the quota receipt, lifecycle fence, broker task, and result;
    # recovery cannot safely reconcile a receipt that was charged first.
    job_id = str(uuid.uuid4())
    finalization_record = _new_finalization_row(
        job_id,
        "ats_deep_analysis",
        user_id,
        {},
    )
    db.add(finalization_record)
    await db.commit()

    # Authenticated callers spend an ai_assists unit. Without this, signing in
    # REMOVED the limit — anonymous callers got a 2-use trial while signed-in
    # users got unlimited LLM-backed deep analysis on the platform key. A BYOK
    # caller pays their own provider, so nothing is charged.
    quota_ticket = None
    if user_id is not None and not api_key:
        from .job_routes import _resolve_user_plan

        try:
            quota_ticket = await entitlement_service.enforce_quota(
                "ai_assists",
                user_id=user_id,
                plan=await _resolve_user_plan(db, user_id),
                job_id=job_id,
            )
        except Exception:
            await db.delete(finalization_record)
            await db.commit()
            raise

    # Increment trial counter BEFORE dispatching to avoid counting bypasses on commit failure
    # Only when deep_analysis_trial flag is enabled (trial object exists)
    if user_id is None and deep_trial_enabled and trial is not None:
        trial.usage_count += 1
        trial.last_used = datetime.now(timezone.utc)
        await db.commit()

    async def refund_dispatch_charge() -> None:
        if quota_ticket is not None:
            try:
                await entitlement_service.refund_quota(quota_ticket)
            except Exception as exc:
                logger.error("Failed to refund deep-analysis quota", extra={"error_type": type(exc).__name__})
        if user_id is None and deep_trial_enabled and trial is not None:
            try:
                trial.usage_count = max(0, trial.usage_count - 1)
                await db.commit()
            except Exception:
                await db.rollback()

    async def cleanup_deep_state() -> None:
        """Remove pre-dispatch state and its lifecycle fence together."""
        await _delete_initial_redis_state(job_id, user_id)
        try:
            redis = await get_redis_client()
            await redis.delete(lifecycle_key(job_id))
        except Exception:
            logger.warning("Failed to remove deep-analysis lifecycle %s", job_id, exc_info=True)

    try:
        await _write_deep_analysis_redis_state(job_id, user_id)
    except Exception as e:
        logger.error(
            "Redis state write failed for deep-analysis job %s",
            job_id,
            extra={"error_type": type(e).__name__},
        )
        await cleanup_deep_state()
        try:
            await db.delete(finalization_record)
            await db.commit()
        except Exception:
            await db.rollback()
        await refund_dispatch_charge()
        raise HTTPException(
            status_code=503,
            detail="Deep analysis service temporarily unavailable. Please try again.",
        )

    dispatch_attempted = False
    try:
        # Start the durable dispatch fence immediately before the external
        # broker call.  This applies to platform-metered, BYOK, and anonymous
        # jobs alike so a worker cannot publish outside the cancellation/fence
        # protocol, even when no quota receipt is present.
        await _mark_dispatch_started(job_id)
        dispatch_attempted = True
        await submit_async(
            submit_deep_analyze_ats,
            latex_content=request.latex_content,
            job_id=job_id,
            job_description=request.job_description,
            api_key=api_key,
            industry_override=request.industry_override,
            metadata={"user_id": user_id},
            quota_refund=quota_ticket.refund_payload() if quota_ticket else None,
        )
        await _mark_dispatch_accepted(job_id)
    except Exception as e:
        logger.error(
            "Failed to enqueue deep analysis job %s",
            job_id,
            extra={"error_type": type(e).__name__},
        )
        if dispatch_attempted:
            # The broker may have accepted the task before its response was
            # lost. Keep the lifecycle, initial state, and receipt so cleanup
            # can fence/refund only after the dispatch deadline; never issue a
            # duplicate by asking the client to retry this request.
            logger.error("Ambiguous deep-analysis dispatch for job %s", job_id, exc_info=True)
            return DeepAnalyzeResponse(
                success=True,
                job_id=job_id,
                uses_remaining=uses_remaining,
                message="Deep analysis job submitted. Subscribe to WebSocket for live results.",
            )
        await cleanup_deep_state()
        # Refund only a failure proven to occur before broker submission.
        await refund_dispatch_charge()
        raise HTTPException(
            status_code=503,
            detail="Deep analysis service temporarily unavailable. Please try again.",
        )

    return DeepAnalyzeResponse(
        success=True,
        job_id=job_id,
        uses_remaining=uses_remaining,
        message="Deep analysis job submitted. Subscribe to WebSocket for live results.",
    )


@router.post(
    "/semantic-match",
    response_model=SemanticMatchResponse,
    dependencies=[Depends(require_feature("ats_deep"))],
)
async def semantic_match_resumes(
    request: SemanticMatchRequest,
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required),
):
    """Rank user resumes by semantic similarity to a job description."""
    try:
        from ..services.embedding_service import embedding_service
    except ImportError:
        raise HTTPException(status_code=503, detail="Embedding service not available")

    # Fetch resumes (filtered by IDs if provided)
    q = select(Resume).where(
        Resume.user_id == user_id,
        Resume.archived_at.is_(None),
    )
    if request.resume_ids:
        q = select(Resume).where(Resume.user_id == user_id, Resume.id.in_(request.resume_ids))
    result = await db.execute(q)
    resumes = result.scalars().all()

    if not resumes:
        return SemanticMatchResponse(success=True, results=[], message="No resumes found")

    jd_text = request.job_description

    # Per-resume cache key = hash(JD + resume content). Including the resume's
    # LaTeX (from which the embedding is derived) means editing a resume yields a
    # new key, so a stale ResumeJobMatch row is never returned after an edit.
    def _match_hash(latex_content: Optional[str]) -> str:
        payload = f"{request.job_description}\x00{latex_content or ''}"
        return hashlib.sha256(payload.encode()).hexdigest()

    # Split into resumes that can be matched now vs. those still awaiting an embedding.
    ready_resumes = [r for r in resumes if r.content_embedding]
    resume_match_hash = {str(r.id): _match_hash(r.latex_content) for r in ready_resumes}

    match_results: List[SemanticMatchResultItem] = []

    # Resumes without an embedding: report + fire a background embed task.
    for resume in resumes:
        if resume.content_embedding:
            continue
        match_results.append(
            SemanticMatchResultItem(
                resume_id=str(resume.id),
                resume_title=resume.title or "Untitled",
                similarity_score=None,
                matched_keywords=[],
                missing_keywords=[],
                semantic_gaps={},
                note="Embedding not yet computed. Please try again in a moment.",
            )
        )
        if settings.OPENAI_API_KEY:
            try:
                from ..workers.ats_worker import submit_embed_resume

                await submit_async(submit_embed_resume, str(resume.id), resume.latex_content or "")
            except Exception:
                pass

    # --- Batched cache lookup (single query for all ready resumes) ---
    cache_by_key: Dict[tuple, ResumeJobMatch] = {}
    if ready_resumes:
        cached_rows = await db.execute(
            select(ResumeJobMatch).where(ResumeJobMatch.resume_id.in_(list(resume_match_hash.keys())))
        )
        for row in cached_rows.scalars().all():
            cache_by_key[(row.resume_id, row.jd_hash)] = row

    jd_emb = None  # embed JD lazily, only on the first cache miss
    new_cache_rows: List[ResumeJobMatch] = []

    for resume in ready_resumes:
        rid = str(resume.id)
        match_key = resume_match_hash[rid]
        cached_row = cache_by_key.get((rid, match_key))

        if cached_row is not None:
            match_results.append(
                SemanticMatchResultItem(
                    resume_id=rid,
                    resume_title=resume.title or "Untitled",
                    similarity_score=cached_row.similarity_score,
                    matched_keywords=cached_row.matched_keywords or [],
                    missing_keywords=cached_row.missing_keywords or [],
                    semantic_gaps=cached_row.semantic_gaps or {},
                )
            )
            continue

        # --- Cache miss: embed JD on first need, then compute match ---
        if jd_emb is None:
            try:
                jd_emb = await embedding_service.embed_job_description(request.job_description)
            except Exception as e:
                logger.error("JD embedding failed", extra={"error_type": type(e).__name__})
                raise HTTPException(status_code=500, detail="Failed to embed job description")

        resume_text = ats_scoring_service._extract_text_from_latex(resume.latex_content)
        match = await embedding_service.semantic_keyword_match(resume.content_embedding, jd_emb, jd_text, resume_text)

        new_cache_rows.append(
            ResumeJobMatch(
                user_id=user_id,
                resume_id=rid,
                jd_hash=match_key,
                similarity_score=match["similarity_score"],
                matched_keywords=match["matched_keywords"],
                missing_keywords=match["missing_keywords"],
                semantic_gaps=match["semantic_gaps"],
            )
        )

        match_results.append(
            SemanticMatchResultItem(
                resume_id=rid,
                resume_title=resume.title or "Untitled",
                similarity_score=match["similarity_score"],
                matched_keywords=match["matched_keywords"],
                missing_keywords=match["missing_keywords"],
                semantic_gaps=match["semantic_gaps"],
            )
        )

    # --- Single deferred cache write for all misses ---
    if new_cache_rows:
        try:
            db.add_all(new_cache_rows)
            await db.commit()
        except Exception as cache_err:
            logger.warning(f"Cache write failed for semantic match: {cache_err}")
            await db.rollback()

    match_results.sort(key=lambda x: x.similarity_score if x.similarity_score is not None else -1, reverse=True)

    returned = match_results[:10]
    return SemanticMatchResponse(
        success=True,
        results=returned,
        message=f"Ranked {len(returned)} of {len(match_results)} resumes by JD similarity",
    )


# Helper functions
def _get_category_recommendations(category: str, score: float) -> List[str]:
    """Get specific recommendations for a category based on score."""
    recommendations = {
        "formatting": [
            "Use standard fonts like Arial or Calibri",
            "Remove tables, graphics, and complex formatting",
            "Ensure consistent spacing and alignment",
            "Use simple bullet points instead of complex lists",
        ],
        "structure": [
            "Add missing required sections (contact, experience, education)",
            "Include recommended sections (summary, skills)",
            "Organize content in logical order",
            "Use clear section headers",
        ],
        "content": [
            "Include more action verbs and strong language",
            "Add quantifiable achievements with specific numbers",
            "Align content with job requirements",
            "Remove irrelevant or outdated information",
        ],
        "keywords": [
            "Include more relevant industry keywords",
            "Add technical skills and competencies",
            "Use job description terminology",
            "Balance keyword density naturally",
        ],
        "readability": [
            "Use shorter, more concise sentences",
            "Remove passive voice constructions",
            "Eliminate filler words and redundancy",
            "Maintain professional tone throughout",
        ],
    }

    return recommendations.get(category, ["Improve overall quality and relevance"])


# ── Feature 50: ATS Simulator ─────────────────────────────────────────────────


class AtsSimulateRequest(BaseModel):
    latex_content: str = Field(..., max_length=200_000)
    ats_name: str = Field(..., description="ATS system key (e.g. 'taleo', 'greenhouse')")


class AtsIssueOut(BaseModel):
    type: str
    severity: str
    description: str
    line_range: str


class AtsSimulateResponse(BaseModel):
    ats_label: str
    plain_text_view: str
    issues: List[AtsIssueOut]
    score: int
    recommendations: List[str]
    cached: bool = False


def _ats_simulate_cache_key(latex_content: str, ats_name: str) -> str:
    # Length-prefix each field to avoid separator collision on free-form input
    payload = f"{len(latex_content)}:{latex_content}\x00{len(ats_name)}:{ats_name}"
    digest = hashlib.sha256(payload.encode()).hexdigest()[:16]
    return f"ats:simulate:{digest}"


@router.get("/simulate/profiles")
async def list_ats_profiles() -> dict:
    """Return all available ATS system profiles (no auth required)."""
    return {"profiles": [{"key": k, "label": v["label"], "tier": v["tier"]} for k, v in ATS_PROFILES.items()]}


@router.post("/simulate", response_model=AtsSimulateResponse)
async def simulate_ats(
    request: AtsSimulateRequest,
    http_request: Request,
    user_id: Optional[str] = Depends(get_current_user_optional),
) -> AtsSimulateResponse:
    """
    Simulate how a target ATS system would parse the résumé.

    Returns the plain-text view the ATS would see, detected compatibility
    issues with severity ratings, a 0–100 score, and actionable recommendations.
    Responses are cached by content+ATS hash for 30 minutes.
    """
    if not await _rate_limit_ok(
        f"ratelimit:ats-rule:simulate:{_rate_limit_client(http_request)}",
        _RULE_ENDPOINT_IP_LIMIT,
        _RULE_ENDPOINT_IP_WINDOW,
    ):
        raise HTTPException(status_code=429, detail="Too many requests. Please slow down.")

    if request.ats_name not in ATS_PROFILES:
        valid = sorted(ATS_PROFILES.keys())
        raise HTTPException(
            status_code=422,
            detail=f"Unknown ats_name '{request.ats_name}'. Valid values: {valid}",
        )

    # Redis cache (best-effort — fail open)
    cache_key = _ats_simulate_cache_key(request.latex_content, request.ats_name)
    try:
        r = await get_redis_client()
        cached_raw = await r.get(cache_key)
        if cached_raw:
            cached_data = json.loads(cached_raw)
            cached_data["cached"] = True
            return AtsSimulateResponse(**cached_data)
    except Exception:
        pass

    try:
        result = ats_simulator_service.simulate(request.latex_content, request.ats_name)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid LaTeX or ATS simulation input.") from exc
    except Exception as exc:
        logger.error("ATS simulation failed", extra={"error_type": type(exc).__name__})
        raise HTTPException(status_code=500, detail="ATS simulation failed")

    issues_out = [
        AtsIssueOut(
            type=issue.type,
            severity=issue.severity,
            description=issue.description,
            line_range=issue.line_range,
        )
        for issue in result.issues
    ]

    response = AtsSimulateResponse(
        ats_label=result.ats_label,
        plain_text_view=result.plain_text_view,
        issues=issues_out,
        score=result.score,
        recommendations=result.recommendations,
        cached=False,
    )

    # Write to cache (best-effort)
    try:
        r = await get_redis_client()
        cache_payload = response.model_dump()
        cache_payload.pop("cached", None)
        await r.set(cache_key, json.dumps(cache_payload), ex=1800)
    except Exception:
        pass

    return response


# ── Feature 54 — Keyword Density Map ────────────────────────────────────────


class KeywordDensityRequest(BaseModel):
    resume_latex: str = Field(..., max_length=200_000)
    job_description: str = Field(..., max_length=20_000)


class KeywordEntry(BaseModel):
    keyword: str
    status: str  # "present" | "partial" | "missing"
    count: int  # occurrences in plain text
    required: bool  # required vs preferred
    suggested_location: Optional[str]  # "Skills section" | "Experience section"


class KeywordDensityResponse(BaseModel):
    keywords: List[KeywordEntry]
    coverage_score: int  # 0–100


# Tech skill terms that belong in Skills section
_TECH_TERMS = frozenset(
    {
        "python",
        "javascript",
        "typescript",
        "java",
        "golang",
        "rust",
        "kotlin",
        "swift",
        "ruby",
        "php",
        "scala",
        "sql",
        "nosql",
        "postgresql",
        "mysql",
        "mongodb",
        "redis",
        "elasticsearch",
        "aws",
        "gcp",
        "azure",
        "docker",
        "kubernetes",
        "terraform",
        "react",
        "angular",
        "vue",
        "node",
        "django",
        "flask",
        "fastapi",
        "spring",
        "rails",
        "graphql",
        "rest",
        "grpc",
        "hadoop",
        "spark",
        "kafka",
        "airflow",
        "mlops",
        "pytorch",
        "tensorflow",
        "git",
        "linux",
        "bash",
        "ci",
        "devops",
        "agile",
        "scrum",
    }
)


def _suggested_location(keyword: str) -> str:
    return "Skills section" if keyword.lower() in _TECH_TERMS else "Experience section"


def _stem(word: str) -> str:
    """Very lightweight suffix-stripping for partial matching."""
    for suffix in ("tion", "ment", "ing", "ness", "ity", "ies", "ed", "er", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: len(word) - len(suffix)]
    return word


def _keyword_density_cache_key(resume_latex: str, job_description: str) -> str:
    # Length-prefix each field to avoid separator collision on free-form input
    payload = f"{len(resume_latex)}:{resume_latex}\x00{len(job_description)}:{job_description}"
    digest = hashlib.sha256(payload.encode()).hexdigest()[:16]
    return f"ats:kd:{digest}"


@router.post("/keyword-density", response_model=KeywordDensityResponse)
async def keyword_density(
    request: KeywordDensityRequest,
    http_request: Request,
    user_id: Optional[str] = Depends(get_current_user_optional),
) -> KeywordDensityResponse:
    """
    Compare JD keywords against the resume and return a density map.

    Each entry reports whether the keyword is present (exact match),
    partial (stemmed match), or missing, plus a suggested insertion
    location and overall coverage score.
    """
    if not await _rate_limit_ok(
        f"ratelimit:ats-rule:keyword-density:{_rate_limit_client(http_request)}",
        _RULE_ENDPOINT_IP_LIMIT,
        _RULE_ENDPOINT_IP_WINDOW,
    ):
        raise HTTPException(status_code=429, detail="Too many requests. Please slow down.")

    # Redis cache (best-effort)
    cache_key = _keyword_density_cache_key(request.resume_latex, request.job_description)
    try:
        r = await get_redis_client()
        raw = await r.get(cache_key)
        if raw:
            data = json.loads(raw)
            return KeywordDensityResponse(**data)
    except Exception:
        pass

    # Extract JD keywords using existing service method
    jd_keywords = ats_scoring_service._extract_keywords_from_job_description(request.job_description)

    # Build plain-text view of resume for matching
    from ..services.latex_text_extractor import extract_prose
    from ..utils import safe_regex as _re

    segments = extract_prose(request.resume_latex)
    resume_text = " ".join(seg.text for seg in segments if seg.text.strip()).lower()
    if not resume_text.strip():
        resume_text = _re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])*(?:\{[^{}]*\})*", " ", request.resume_latex).lower()

    resume_words = set(_re.findall(r"\b[a-z][a-z0-9+#.-]*\b", resume_text))
    resume_stems = {_stem(w) for w in resume_words}

    entries: List[KeywordEntry] = []
    for kw in jd_keywords:
        kw_lower = kw.lower()
        # Word-boundary count to avoid "java" matching inside "javascript"
        count = len(_re.findall(r"\b" + _re.escape(kw_lower) + r"\b", resume_text))
        if count > 0:
            status = "present"
        elif _stem(kw_lower) in resume_stems:
            status = "partial"
            count = 0
        else:
            status = "missing"
            count = 0

        entries.append(
            KeywordEntry(
                keyword=kw,
                status=status,
                count=count,
                required=True,  # all extracted keywords are treated as required
                suggested_location=_suggested_location(kw) if status == "missing" else None,
            )
        )

    # Coverage score: (present + 0.5*partial) / total * 100
    present = sum(1 for e in entries if e.status == "present")
    partial = sum(1 for e in entries if e.status == "partial")
    total = len(entries) or 1
    coverage_score = int(min(100, round((present + 0.5 * partial) / total * 100)))

    response = KeywordDensityResponse(keywords=entries, coverage_score=coverage_score)

    # Cache for 30 min
    try:
        r = await get_redis_client()
        await r.set(cache_key, json.dumps(response.model_dump()), ex=1800)
    except Exception:
        pass

    return response


# ── GET /ats/benchmark ────────────────────────────────────────────────────────


class BenchmarkResponse(BaseModel):
    percentile: Optional[float]  # None when sufficient_data=False
    sample_size: int
    cohort_median: Optional[float]
    cohort_p25: Optional[float]
    cohort_p75: Optional[float]
    industry: str
    sufficient_data: bool
    message: Optional[str] = None
    cohort_label: str
    methodology: str


@router.get("/benchmark", response_model=BenchmarkResponse)
async def get_ats_benchmark(
    ats_score: float,
    industry: str = "general",
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required),
):
    """
    Return the percentile rank of an ATS score within the anonymized Latexy cohort.

    - Results are Redis-cached per normalized score for 1 hour.
    - Rate-limited to 10 calls per user per hour.
    - Only aggregate statistics are returned — no individual resume data.
    - Returns sufficient_data=False with percentile=null when cohort < 50 scores.
    """
    if ats_score < 0 or ats_score > 100:
        raise HTTPException(status_code=422, detail="ats_score must be between 0 and 100")

    # ── Rate limit: 10 calls per user per hour (atomic INCR, TTL set once) ──
    rate_key = f"ratelimit:benchmark:{user_id}"
    if not await _rate_limit_ok(rate_key, _BENCHMARK_LIMIT, _BENCHMARK_WINDOW):
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded: 10 benchmark requests per hour",
        )

    # ── Compute percentile ─────────────────────────────────────────────────
    from ..services.benchmarking_service import benchmarking_service

    result = await benchmarking_service.compute_percentile(
        ats_score=ats_score,
        industry=industry,
        db=db,
    )

    return BenchmarkResponse(
        percentile=result.percentile,
        sample_size=result.sample_size,
        cohort_median=result.cohort_median,
        cohort_p25=result.cohort_p25,
        cohort_p75=result.cohort_p75,
        industry=result.industry,
        sufficient_data=result.sufficient_data,
        message=result.message,
        cohort_label=result.cohort_label,
        methodology=result.methodology,
    )
