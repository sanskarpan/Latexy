"""
ATS Scoring worker — event-driven rebuild.

Replaces asyncio.run(job_status_manager.*) calls with publish_event().
The ATS scoring service call itself uses asyncio.run() because
ats_scoring_service.score_resume() is async but contains only pure
Python CPU work (no Redis, no network I/O), making it safe to call
from a sync Celery worker.
"""

import asyncio
import re
import time
import uuid
from typing import Any, Dict, Optional

from celery.exceptions import SoftTimeLimitExceeded

from ..core.celery_app import celery_app, get_task_priority
from ..core.config import settings
from ..core.logging import get_logger
from ..core.openai_origin import resolve_openai_base_url
from ..core.tracing import traced
from ..services.admin_ats_coverage_service import record_ats_score_keyword_coverage
from ..services.ats_score_dimensions import normalize_profile
from ..services.ats_scoring_service import ats_scoring_service
from ..services.deep_ats_response import DeepATSResponse
from ..services.industry_ats_profiles import detect_industry
from ..services.llm_attempt_recording import (
    classify_exception,
    provider_type_for_base_url,
    record_llm_attempt_async_best_effort,
    response_token_usage,
)
from ..services.llm_model_params import completion_parameter_kwargs
from ..services.prompt_registry import ATS_DEEP_ANALYSIS
from ..workers.event_publisher import (
    get_worker_redis,
    is_cancelled,
    publish_event,
    publish_job_result,
)
from ..workers.job_lifecycle import admit_worker, lifecycle_key
from ..workers.quota_refund import clear_quota_refund_receipt, refund_quota_once

logger = get_logger(__name__)


@celery_app.task(
    bind=True,
    name="app.workers.ats_worker.score_resume_ats_task",
    max_retries=2,
    default_retry_delay=60,
    time_limit=60,
    soft_time_limit=50,
)
def score_resume_ats_task(
    self,
    latex_content: str,
    job_id: Optional[str] = None,
    job_description: Optional[str] = None,
    industry: Optional[str] = None,
    industry_profile_key: Optional[str] = None,  # None = auto-detect; explicit key = override
    locale_key: str = "global",
    user_id: Optional[str] = None,
    user_plan: str = "free",
    device_fingerprint: Optional[str] = None,
    metadata: Optional[Dict] = None,
) -> Dict[str, Any]:
    """
    Score resume for ATS compatibility, publishing progress events.

    Publishes:
      job.started    — when worker picks up the task
      job.progress   — intermediate milestones
      job.completed  — with ATS score and details
      job.failed     — on any error
    """
    if job_id is None:
        job_id = str(uuid.uuid4())

    task_id = self.request.id
    worker_id = f"ats-{task_id}"
    logger.info(f"ATS task {task_id} starting for job {job_id}")

    # API-created ATS jobs carry a lifecycle even though they do not consume a
    # quota ticket. Legacy direct task calls without that record retain the
    # ownerless compatibility path.
    queue_redis = get_worker_redis()
    lifecycle_exists = queue_redis.exists(lifecycle_key(job_id)) in (True, 1, b"1")
    lifecycle_owner = f"{worker_id}:{uuid.uuid4()}"
    if lifecycle_exists and not admit_worker(
        queue_redis,
        job_id,
        lifecycle_owner,
        {"lifecycle": True},
        user_id,
    ):
        return {"success": False, "job_id": job_id, "error": "Job ownership unavailable"}

    publish_event(
        job_id,
        "job.started",
        {
            "worker_id": worker_id,
            "stage": "ats_scoring",
        },
    )

    try:
        if not latex_content or not latex_content.strip():
            error_msg = "LaTeX content is required for ATS scoring"
            publish_job_result(job_id, {"success": False, "job_id": job_id, "error": error_msg})
            publish_event(
                job_id,
                "job.failed",
                {
                    "stage": "ats_scoring",
                    "error_code": "latex_error",
                    "error_message": error_msg,
                    "retryable": False,
                },
            )
            return {"success": False, "job_id": job_id, "error": error_msg}

        publish_event(
            job_id,
            "job.progress",
            {
                "percent": 20,
                "stage": "ats_scoring",
                "message": "Analyzing resume content",
            },
        )

        # Resolve industry profile: explicit key is used as-is; None triggers auto-detection
        if industry_profile_key is not None:
            effective_profile_key = industry_profile_key
        elif job_description:
            effective_profile_key = detect_industry(job_description)
        else:
            effective_profile_key = "generic"

        # score_resume is async but pure-Python — safe to call once with asyncio.run()
        # The comprehensive service is already instrumented (records the metric); wrap
        # only in a span here to avoid double-counting the ATS score.
        start_time = time.time()
        with traced("ats.score", scorer="comprehensive", job_id=job_id):
            scoring_result = asyncio.run(
                ats_scoring_service.score_resume(
                    latex_content=latex_content,
                    job_description=job_description,
                    industry=industry,
                    industry_profile_key=effective_profile_key,
                    locale_key=locale_key,
                )
            )
        scoring_time = time.time() - start_time

        # Record aggregate count-only keyword coverage for the default async
        # scoring path too (the synchronous route instrumented only sync
        # requests previously). Idempotency is keyed by job_id so retries do
        # not duplicate the event; analytics failures never fail the score.
        try:
            if user_id:
                coverage_industry = (
                    getattr(scoring_result, "industry_key", None)
                    or industry
                    or effective_profile_key
                    or "generic"
                )
                profile_key = (
                    normalize_profile(metadata.get("profile"))
                    if isinstance(metadata, dict)
                    else None
                )
                asyncio.run(
                    record_ats_score_keyword_coverage(
                        latex_content=latex_content,
                        job_id=job_id,
                        user_id=user_id,
                        industry_key=coverage_industry,
                        profile=profile_key,
                        has_job_description=bool(
                            job_description and job_description.strip()
                        ),
                    )
                )
        except Exception as coverage_exc:
            logger.warning(
                "ATS keyword coverage instrumentation failed (%s)",
                type(coverage_exc).__name__,
            )

        publish_event(
            job_id,
            "job.progress",
            {
                "percent": 90,
                "stage": "ats_scoring",
                "message": f"Scoring complete: {scoring_result.overall_score:.1f}/100",
            },
        )

        ats_details = {
            "category_scores": scoring_result.category_scores,
            "recommendations": scoring_result.recommendations,
            "strengths": scoring_result.strengths,
            "warnings": scoring_result.warnings,
        }

        result = {
            "success": True,
            "job_id": job_id,
            "ats_score": scoring_result.overall_score,
            "ats_details": ats_details,
            "scoring_time": scoring_time,
            "detailed_analysis": scoring_result.detailed_analysis,
            "user_id": user_id,
            "device_fingerprint": device_fingerprint,
            "industry": industry,
            "industry_label": scoring_result.industry_label,
            "locale_key": scoring_result.locale_key,
            "locale_label": scoring_result.locale_label,
            "score_threshold": scoring_result.score_threshold,
            "calibration_statement": scoring_result.calibration_statement,
        }

        publish_job_result(job_id, result)
        publish_event(
            job_id,
            "job.completed",
            {
                "percent": 100,
                # ATS scoring does not compile a resume or create a PDF.
                # Keep the terminal event explicit so clients never infer an
                # artifact from the analysis job's identifier.
                "pdf_job_id": None,
                "ats_score": scoring_result.overall_score,
                "ats_details": {
                    **ats_details,
                    "industry_label": scoring_result.industry_label,
                    "locale_key": scoring_result.locale_key,
                    "locale_label": scoring_result.locale_label,
                    "score_threshold": scoring_result.score_threshold,
                    "calibration_statement": scoring_result.calibration_statement,
                },
                "changes_made": [],
                "compilation_time": 0.0,
                "optimization_time": 0.0,
                "tokens_used": 0,
            },
        )
        logger.info(f"ATS task {task_id} succeeded for job {job_id}: {scoring_result.overall_score:.1f}/100")
        return result

    except SoftTimeLimitExceeded:
        logger.error("ATS task %s exceeded soft time limit for job %s", task_id, job_id)
        publish_job_result(
            job_id,
            {"success": False, "job_id": job_id, "error": "Task exceeded time limit"},
        )
        publish_event(
            job_id,
            "job.failed",
            {
                "stage": "ats_scoring",
                "error_code": "timeout",
                "error_message": "Task exceeded time limit",
                "retryable": False,
            },
        )
        return {"success": False, "job_id": job_id, "error": "Task exceeded time limit"}

    except Exception as exc:
        logger.error("ATS task %s raised for job %s", task_id, job_id, extra={"error_type": type(exc).__name__})
        retryable = self.request.retries < self.max_retries
        if retryable:
            publish_event(
                job_id,
                "job.retrying",
                {
                    "stage": "ats_scoring",
                    "worker_id": worker_id,
                    "attempt": self.request.retries + 2,
                    "error_message": "ATS scoring is retrying",
                },
            )
            raise self.retry(countdown=60, exc=exc)
        publish_job_result(
            job_id,
            {"success": False, "job_id": job_id, "error": "ATS scoring failed"},
        )
        publish_event(
            job_id,
            "job.failed",
            {
                "stage": "ats_scoring",
                "error_code": "internal",
                "error_message": "ATS scoring failed",
                "retryable": False,
            },
        )
        return {"success": False, "job_id": job_id, "error": "ATS scoring failed"}


@celery_app.task(
    bind=True,
    name="app.workers.ats_worker.analyze_job_description_ats_task",
    max_retries=2,
    default_retry_delay=30,
)
def analyze_job_description_ats_task(
    self,
    job_description: str,
    job_id: Optional[str] = None,
    user_id: Optional[str] = None,
    user_plan: str = "free",
    metadata: Optional[Dict] = None,
) -> Dict[str, Any]:
    """Extract keywords and requirements from a job description."""
    if job_id is None:
        job_id = str(uuid.uuid4())

    task_id = self.request.id
    worker_id = f"ats-jd-{task_id}"
    logger.info(f"ATS JD analysis task {task_id} starting for job {job_id}")

    # API-created JD jobs carry the same lifecycle fence as ATS scoring jobs.
    # Legacy direct task calls without a lifecycle retain the ownerless
    # compatibility path.
    queue_redis = get_worker_redis()
    lifecycle_exists = queue_redis.exists(lifecycle_key(job_id)) in (True, 1, b"1")
    lifecycle_owner = f"{worker_id}:{uuid.uuid4()}"
    if lifecycle_exists and not admit_worker(
        queue_redis,
        job_id,
        lifecycle_owner,
        {"lifecycle": True},
        user_id,
    ):
        return {"success": False, "job_id": job_id, "error": "Job ownership unavailable"}

    publish_event(
        job_id,
        "job.started",
        {
            "worker_id": worker_id,
            "stage": "ats_scoring",
        },
    )

    try:
        if not job_description or not job_description.strip():
            error_msg = "Job description is required for analysis"
            failure_result = {"success": False, "job_id": job_id, "error": error_msg}
            if not publish_job_result(job_id, failure_result):
                return failure_result
            publish_event(
                job_id,
                "job.failed",
                {
                    "stage": "ats_scoring",
                    "error_code": "latex_error",
                    "error_message": error_msg,
                    "retryable": False,
                },
            )
            return {"success": False, "job_id": job_id, "error": error_msg}

        publish_event(
            job_id,
            "job.progress",
            {
                "percent": 20,
                "stage": "ats_scoring",
                "message": "Analyzing job description",
            },
        )

        start_time = time.time()
        keywords = ats_scoring_service._extract_keywords_from_job_description(  # noqa: SLF001
            job_description
        )

        words = job_description.split()
        sentences = job_description.split(".")

        requirement_patterns = [
            r"required?:?\s*([^.]+)",
            r"must have:?\s*([^.]+)",
            r"essential:?\s*([^.]+)",
            r"minimum:?\s*([^.]+)",
        ]
        requirements: list[str] = []
        for pattern in requirement_patterns:
            requirements.extend(re.findall(pattern, job_description, re.IGNORECASE))

        preferred_patterns = [
            r"preferred?:?\s*([^.]+)",
            r"nice to have:?\s*([^.]+)",
            r"bonus:?\s*([^.]+)",
            r"plus:?\s*([^.]+)",
        ]
        preferred: list[str] = []
        for pattern in preferred_patterns:
            preferred.extend(re.findall(pattern, job_description, re.IGNORECASE))

        industry_indicators = {
            "technology": ["software", "programming", "development", "tech", "IT"],
            "finance": ["financial", "banking", "investment", "accounting"],
            "healthcare": ["medical", "healthcare", "clinical", "patient"],
            "marketing": ["marketing", "advertising", "brand", "campaign"],
            "sales": ["sales", "revenue", "client", "customer"],
        }
        detected_industry = "general"
        for ind, indicators in industry_indicators.items():
            if any(i.lower() in job_description.lower() for i in indicators):
                detected_industry = ind
                break

        analysis_time = time.time() - start_time

        publish_event(
            job_id,
            "job.progress",
            {
                "percent": 90,
                "stage": "ats_scoring",
                "message": "Analysis complete",
            },
        )

        result = {
            "success": True,
            "job_id": job_id,
            "keywords": keywords[:15],
            "requirements": requirements[:10],
            "preferred_qualifications": preferred[:10],
            "detected_industry": detected_industry,
            "analysis_metrics": {
                "word_count": len(words),
                "sentence_count": len(sentences),
                "keyword_count": len(keywords),
            },
            "analysis_time": analysis_time,
            "user_id": user_id,
        }

        if not publish_job_result(job_id, result):
            return {"success": False, "job_id": job_id, "error": "Job result publication rejected"}
        publish_event(
            job_id,
            "job.completed",
            {
                "percent": 100,
                # Job-description analysis has no resume/PDF artifact.
                "pdf_job_id": None,
                # This job only analyses the job description — no resume was
                # scored, so send None (not a fake 0.0) to avoid a misleading
                # 0/100 "Poor" verdict on the client.
                "ats_score": None,
                "ats_details": {"detected_industry": detected_industry},
                "changes_made": [],
                "compilation_time": 0.0,
                "optimization_time": 0.0,
                "tokens_used": 0,
            },
        )
        return result

    except Exception as exc:
        logger.error("ATS JD analysis task %s raised", task_id, extra={"error_type": type(exc).__name__})
        retryable = self.request.retries < self.max_retries
        if retryable:
            publish_event(
                job_id,
                "job.retrying",
                {
                    "stage": "ats_scoring",
                    "worker_id": worker_id,
                    "attempt": self.request.retries + 2,
                    "error_message": "Job description analysis is retrying",
                },
            )
            raise self.retry(countdown=30, exc=exc)
        failure_result = {"success": False, "job_id": job_id, "error": "Job description analysis failed"}
        if not publish_job_result(job_id, failure_result):
            return failure_result
        publish_event(
            job_id,
            "job.failed",
            {
                "stage": "ats_scoring",
                "error_code": "internal",
                "error_message": "Job description analysis failed",
                "retryable": False,
            },
        )
        return failure_result


# ------------------------------------------------------------------ #
#  Submission helpers                                                  #
# ------------------------------------------------------------------ #


def submit_ats_scoring(
    latex_content: str,
    job_id: str,
    job_description: Optional[str] = None,
    industry: Optional[str] = None,
    industry_profile_key: Optional[str] = None,
    locale_key: str = "global",
    user_id: Optional[str] = None,
    user_plan: str = "free",
    device_fingerprint: Optional[str] = None,
    priority: Optional[int] = None,
    metadata: Optional[Dict] = None,
) -> str:
    """Enqueue score_resume_ats_task on the ats queue."""
    from ..services.entitlement_service import entitlement_service

    # An omitted profile normally triggers auto-detection from the JD. A
    # disabled profiles capability must use generic scoring on that path too.
    if not entitlement_service.sync_has_feature("d19", user_plan, user_id=user_id):
        industry, industry_profile_key, locale_key = "generic", "generic", "global"
    if priority is None:
        priority = get_task_priority(user_plan)

    import os

    if os.environ.get("DEPLOY_TARGET") == "modal":
        from ..core.modal_dispatch import spawn

        spawn(
            "run_ats_task",
            {
                "latex_content": latex_content,
                "job_id": job_id,
                "job_description": job_description,
                "industry": industry,
                "industry_profile_key": industry_profile_key,
                "locale_key": locale_key,
                "user_id": user_id,
                "user_plan": user_plan,
                "device_fingerprint": device_fingerprint,
                "metadata": metadata,
            },
        )
        logger.info(f"Modal spawn: ATS scoring for job {job_id}")
        return job_id

    score_resume_ats_task.apply_async(
        args=[latex_content],
        kwargs={
            "job_id": job_id,
            "job_description": job_description,
            "industry": industry,
            "industry_profile_key": industry_profile_key,
            "locale_key": locale_key,
            "user_id": user_id,
            "user_plan": user_plan,
            "device_fingerprint": device_fingerprint,
            "metadata": metadata,
        },
        priority=priority,
        queue="ats",
    )
    logger.info(f"Submitted ATS scoring for job {job_id}")
    return job_id


def submit_job_description_analysis(
    job_description: str,
    job_id: str,
    user_id: Optional[str] = None,
    user_plan: str = "free",
    priority: Optional[int] = None,
    metadata: Optional[Dict] = None,
) -> str:
    """Enqueue analyze_job_description_ats_task on the ats queue."""
    if priority is None:
        priority = get_task_priority(user_plan)

    import os

    if os.environ.get("DEPLOY_TARGET") == "modal":
        from ..core.modal_dispatch import spawn

        spawn(
            "run_jd_analysis_task",
            {
                "job_description": job_description,
                "job_id": job_id,
                "user_id": user_id,
                "user_plan": user_plan,
                "metadata": metadata,
            },
        )
        logger.info(f"Modal spawn: JD analysis for job {job_id}")
        return job_id

    analyze_job_description_ats_task.apply_async(
        args=[job_description],
        kwargs={
            "job_id": job_id,
            "user_id": user_id,
            "user_plan": user_plan,
            "metadata": metadata,
        },
        priority=priority,
        queue="ats",
    )
    logger.info(f"Submitted JD analysis for job {job_id}")
    return job_id


# ------------------------------------------------------------------ #
#  Layer 2 — Deep LLM Analysis Task                                  #
# ------------------------------------------------------------------ #

_DEEP_ANALYSIS_PROMPT = """You are an expert ATS (Applicant Tracking System) resume analyst.
Analyze the following resume text and return a detailed JSON analysis.

Resume text:
{resume_text}

{jd_section}

Return ONLY valid JSON (no markdown) with this exact structure:
{{
  "overall_score": <integer 0-100>,
  "overall_feedback": "<2-3 sentence overall assessment>",
  "sections": [
    {{
      "name": "<section name>",
      "score": <integer 0-100>,
      "strengths": ["<strength 1>", "<strength 2>"],
      "improvements": ["<improvement 1>", "<improvement 2>"],
      "rewrite_suggestion": "<optional one-sentence rewrite tip>"
    }}
  ],
  "ats_compatibility": {{
    "score": <integer 0-100>,
    "issues": ["<issue 1>", "<issue 2>"],
    "keyword_gaps": ["<missing keyword 1>", "<missing keyword 2>"]
  }},
  "job_match": null
}}

Be specific, actionable, and honest. Score strictly (90+ = excellent, 70-89 = good, 50-69 = needs work, <50 = poor)."""

_DEEP_ANALYSIS_PROMPT_WITH_JD = """You are an expert ATS resume analyst.
Analyze the following resume against the provided job description.

Resume text:
{resume_text}

Job Description:
{job_description}

Return ONLY valid JSON (no markdown) with this exact structure:
{{
  "overall_score": <integer 0-100>,
  "overall_feedback": "<2-3 sentence overall assessment>",
  "sections": [
    {{
      "name": "<section name>",
      "score": <integer 0-100>,
      "strengths": ["<strength 1>"],
      "improvements": ["<improvement 1>"],
      "rewrite_suggestion": "<optional rewrite tip>"
    }}
  ],
  "ats_compatibility": {{
    "score": <integer 0-100>,
    "issues": ["<ats issue>"],
    "keyword_gaps": ["<missing keyword>"]
  }},
  "job_match": {{
    "score": <integer 0-100>,
    "matched_requirements": ["<matched req>"],
    "missing_requirements": ["<missing req>"],
    "recommendation": "<one sentence on fit>"
  }}
}}"""


def _finish_deep_terminal(
    job_id: str,
    result: Dict[str, Any],
    event_type: str,
    event_payload: Dict[str, Any],
    quota_refund: Optional[Dict[str, Any]],
) -> bool:
    """Store a fenced terminal result before emitting its terminal event."""
    if not publish_job_result(job_id, result):
        # An expired/taken-over lease is reconciled by cleanup.  In particular,
        # do not refund here: a worker that lost the fence cannot prove that no
        # accepted work will still complete.
        return False

    entry_id = publish_event(job_id, event_type, event_payload)
    if result.get("success") is True:
        if entry_id and quota_refund:
            clear_quota_refund_receipt(job_id)
    elif quota_refund:
        # The accepted failure result fenced the lifecycle before this refund.
        refund_quota_once(job_id, quota_refund, expected_dimension="ai_assists")
    # A successfully published failure/cancellation event is still an
    # unsuccessful task outcome; callers must not interpret event acceptance
    # as a fabricated AI success.
    return bool(entry_id) and result.get("success") is True


def _deep_job_cancelled(job_id: str) -> bool:
    """Cancellation polling must remain safe for legacy/no-Redis unit calls."""
    try:
        return is_cancelled(job_id)
    except Exception:
        return False


async def _async_deep_analyze(
    task,
    latex_content: str,
    job_id: str,
    job_description: Optional[str],
    api_key: Optional[str],
    industry_override: Optional[str] = None,
    quota_refund: Optional[Dict[str, Any]] = None,
) -> bool:
    """Async implementation of deep analysis task."""
    import time

    from openai import AsyncOpenAI

    start_time = time.time()

    publish_event(
        job_id,
        "job.started",
        {
            "worker_id": f"deep-ats-{job_id[:8]}",
            "stage": "deep_analysis",
        },
    )

    if _deep_job_cancelled(job_id):
        return _finish_deep_terminal(
            job_id,
            {"success": False, "job_id": job_id, "cancelled": True},
            "job.cancelled",
            {"stage": "deep_analysis"},
            quota_refund,
        )

    # Extract text
    resume_text = ats_scoring_service._extract_text_from_latex(latex_content)  # noqa: SLF001
    if not resume_text.strip():
        return _finish_deep_terminal(
            job_id,
            {"success": False, "job_id": job_id, "error": "Could not extract text from LaTeX content"},
            "job.failed",
            {
                "stage": "deep_analysis",
                "error_code": "latex_error",
                "error_message": "Could not extract text from LaTeX content",
                "retryable": False,
            },
            quota_refund,
        )

    publish_event(
        job_id,
        "job.progress",
        {
            "percent": 20,
            "stage": "deep_analysis",
            "message": "Analysing resume with AI...",
        },
    )

    # Build prompt
    if job_description:
        prompt = _DEEP_ANALYSIS_PROMPT_WITH_JD.format(
            resume_text=resume_text[:8000],
            job_description=job_description[:3000],
        )
    else:
        jd_section = ""
        prompt = _DEEP_ANALYSIS_PROMPT.format(
            resume_text=resume_text[:8000],
            jd_section=jd_section,
        )

    # Call OpenAI
    resolved_key = api_key or settings.OPENAI_API_KEY
    if not resolved_key:
        return _finish_deep_terminal(
            job_id,
            {"success": False, "job_id": job_id, "error": "No OpenAI API key configured"},
            "job.failed",
            {
                "stage": "deep_analysis",
                "error_code": "config_error",
                "error_message": "No OpenAI API key configured",
                "retryable": False,
            },
            quota_refund,
        )

    if _deep_job_cancelled(job_id):
        return _finish_deep_terminal(
            job_id,
            {"success": False, "job_id": job_id, "cancelled": True},
            "job.cancelled",
            {"stage": "deep_analysis"},
            quota_refund,
        )

    publish_event(
        job_id,
        "job.progress",
        {
            "percent": 40,
            "stage": "deep_analysis",
            "message": "Calling LLM for section-by-section analysis...",
        },
    )

    base_url = resolve_openai_base_url(resolved_key, platform_key=not api_key)
    provider = provider_type_for_base_url(base_url, default="openai")
    model_name = settings.OPENAI_MODEL
    attempt_identity = {
        "provider": provider,
        "model": model_name,
        "feature": "ats_deep_analysis",
        "plan": "unknown",
        "requested_provider": provider,
        "requested_model": model_name,
        "fallback_reason": "none",
        "prompt_id": ATS_DEEP_ANALYSIS.prompt_id,
        "prompt_version": ATS_DEEP_ANALYSIS.prompt_version,
    }
    # Close the provider transport on success, errors, and cancellation. Keep
    # provider retries below Celery's job-level retry/time-limit boundary.
    async with AsyncOpenAI(
        api_key=resolved_key,
        base_url=base_url,
        timeout=60.0,
        max_retries=0,
    ) as client:
        attempt_started = time.perf_counter()
        try:
            response = await client.chat.completions.create(
                model=model_name,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": "You are an expert resume analyst. Return only valid JSON."},
                    {"role": "user", "content": prompt},
                ],
                **completion_parameter_kwargs(
                    model_name, max_tokens=2000, temperature=0.3
                ),
            )
        except BaseException as exc:
            status, error_class, _ = classify_exception(exc)
            await record_llm_attempt_async_best_effort(
                **attempt_identity,
                attempt_number=1,
                status=status,
                retry_reason="none",
                error_class=error_class,
                latency_ms=(time.perf_counter() - attempt_started) * 1000,
                exc=exc,
            )
            raise
        input_tokens, output_tokens = response_token_usage(response)
        await record_llm_attempt_async_best_effort(
            **attempt_identity,
            attempt_number=1,
            status="success",
            retry_reason="none",
            latency_ms=(time.perf_counter() - attempt_started) * 1000,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

    publish_event(
        job_id,
        "job.progress",
        {
            "percent": 80,
            "stage": "deep_analysis",
            "message": "Parsing analysis results...",
        },
    )

    tokens_used = response.usage.total_tokens if response.usage else 0
    analysis_time = time.time() - start_time

    # Parse response
    try:
        result = DeepATSResponse.model_validate_json(
            response.choices[0].message.content or ""
        ).model_dump()
    except Exception:
        # A malformed provider response is not evidence of a poor resume.
        # Never fabricate a scored successful assessment from parsing failure.
        return _finish_deep_terminal(
            job_id,
            {"success": False, "job_id": job_id, "error": "Invalid AI analysis response"},
            "job.failed",
            {
                "stage": "deep_analysis", "error_code": "invalid_response",
                "error_message": "AI analysis returned an invalid response. Please retry.",
                "retryable": False,
            },
            quota_refund,
        )

    # Compute multi-dimensional scores (rule-based, fast) + industry calibration
    multi_dim_scores: dict = {}
    industry_key: Optional[str] = None
    industry_label: Optional[str] = None
    try:
        scoring_result = await ats_scoring_service.score_resume(
            latex_content=latex_content,
            job_description=job_description,
            # A disabled profiles capability is snapshotted as "generic" at
            # admission. Suppress JD auto-detection as well as explicit keys.
            industry="generic" if industry_override == "generic" else None,
            industry_profile_key=industry_override or "generic",
        )
        multi_dim_scores = scoring_result.multi_dim_scores or {}
        industry_key = scoring_result.industry_key
        industry_label = scoring_result.industry_label
    except Exception as exc:
        logger.warning("Multi-dim scoring failed for job %s", job_id,
                       extra={"error_type": type(exc).__name__})

    if _deep_job_cancelled(job_id):
        return _finish_deep_terminal(
            job_id,
            {"success": False, "job_id": job_id, "cancelled": True},
            "job.cancelled",
            {"stage": "deep_analysis"},
            quota_refund,
        )

    # Persist an accepted result before either completion event. A fenced
    # worker must not present an assessment that REST cannot retrieve. Keep
    # the rule-based calibration alongside the validated LLM response: the
    # WebSocket event carries these fields, so the durable REST replay must
    # carry them too when the stream has expired or delivery was missed.
    durable_analysis = {
        **result,
        "multi_dim_scores": multi_dim_scores,
        "industry_key": industry_key,
        "industry_label": industry_label,
        "tokens_used": tokens_used,
        "analysis_time": analysis_time,
    }
    accepted_result = publish_job_result(
        job_id,
        {
            "success": True,
            "job_id": job_id,
            "deep_analysis": durable_analysis,
            "tokens_used": tokens_used,
            "analysis_time": analysis_time,
        },
    )
    if not accepted_result:
        return False

    # Publish deep_complete event
    publish_event(
        job_id,
        "ats.deep_complete",
        {
            "overall_score": result.get("overall_score", 0),
            "overall_feedback": result.get("overall_feedback", ""),
            "sections": result.get("sections", []),
            "ats_compatibility": result.get("ats_compatibility", {}),
            "job_match": result.get("job_match"),
            "tokens_used": tokens_used,
            "analysis_time": analysis_time,
            "multi_dim_scores": multi_dim_scores,
            "industry_key": industry_key,
            "industry_label": industry_label,
        },
    )

    completion_entry = publish_event(
        job_id,
        "job.completed",
        {
            "percent": 100,
            # Deep ATS analysis returns structured guidance, not a compiled PDF.
            "pdf_job_id": None,
            "ats_score": float(result.get("overall_score", 0)),
            "ats_details": {
                "category_scores": {},
                "recommendations": [],
                "strengths": [],
                "warnings": [],
            },
            "changes_made": [],
            "compilation_time": 0.0,
            "optimization_time": analysis_time,
            "tokens_used": tokens_used,
        },
    )

    if quota_refund and completion_entry:
        clear_quota_refund_receipt(job_id)
    logger.info(f"Deep analysis complete for job {job_id}: {result.get('overall_score')}/100")
    return bool(completion_entry)


@celery_app.task(
    bind=True,
    name="app.workers.ats_worker.deep_analyze_ats_task",
    queue="ats",
    max_retries=1,
    default_retry_delay=30,
    time_limit=120,
    soft_time_limit=100,
)
def deep_analyze_ats_task(
    self,
    latex_content: str,
    job_id: Optional[str] = None,
    job_description: Optional[str] = None,
    api_key: Optional[str] = None,
    industry_override: Optional[str] = None,
    metadata: Optional[Dict] = None,
    quota_refund: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Deep LLM-powered ATS analysis task.
    Uses gpt-4o-mini with JSON mode for structured section-by-section feedback.
    """
    if job_id is None:
        job_id = str(uuid.uuid4())

    # The job id is stable across Celery/Modal retries, but the ownership token
    # must not be: a late first attempt must never adopt the newer attempt's
    # epoch and publish after a lease takeover.
    lifecycle_owner = f"deep-ats-{job_id}:{uuid.uuid4()}"
    queue_redis = None
    lifecycle_exists = False
    try:
        queue_redis = get_worker_redis()
        lifecycle_exists = queue_redis.exists(lifecycle_key(job_id)) in (True, 1, b"1")
    except Exception:
        if quota_refund:
            logger.exception("Deep ATS lifecycle Redis unavailable for %s", job_id)
            return {
                "success": False,
                "job_id": job_id,
                "error": "Job ownership unavailable",
            }

    # Every API-created deep job has a lifecycle fence, including BYOK and
    # anonymous jobs.  Legacy direct invocations without that record retain
    # the ownerless compatibility path.
    if quota_refund or lifecycle_exists:
        if queue_redis is None or not admit_worker(
            queue_redis,
            job_id,
            lifecycle_owner,
            quota_refund or {"lifecycle": True},
            None,
        ):
            return {
                "success": False,
                "job_id": job_id,
                "error": "Job ownership unavailable",
            }

    logger.info(f"Deep ATS analysis starting for job {job_id}")

    try:
        success = asyncio.run(
            _async_deep_analyze(
                self,
                latex_content,
                job_id,
                job_description,
                api_key,
                industry_override,
                quota_refund,
            )
        )
        return {"success": bool(success), "job_id": job_id}
    except SoftTimeLimitExceeded:
        logger.error(f"Deep ATS analysis exceeded soft time limit for job {job_id}", exc_info=True)
        _finish_deep_terminal(
            job_id,
            {"success": False, "job_id": job_id, "error": "Task exceeded time limit"},
            "job.failed",
            {
                "stage": "deep_analysis",
                "error_code": "timeout",
                "error_message": "Task exceeded time limit",
                "retryable": False,
            },
            quota_refund,
        )
        return {"success": False, "job_id": job_id, "error": "Task exceeded time limit"}

    except asyncio.CancelledError:
        logger.info("Deep ATS analysis cancelled for job %s", job_id)
        _finish_deep_terminal(
            job_id,
            {"success": False, "job_id": job_id, "cancelled": True},
            "job.cancelled",
            {"stage": "deep_analysis"},
            quota_refund,
        )
        return {"success": False, "job_id": job_id, "cancelled": True}

    except Exception as exc:
        logger.error("Deep ATS analysis failed for job %s", job_id, extra={"error_type": type(exc).__name__})
        retryable = self.request.retries < self.max_retries
        if retryable:
            # Keep the receipt/lifecycle alive across a Celery retry.  A
            # retrying event explicitly releases the current lease so the next
            # delivery can claim it; no refund is due yet.
            publish_event(
                job_id,
                "job.retrying",
                {
                    "stage": "deep_analysis",
                    "worker_id": lifecycle_owner,
                    "attempt": self.request.retries + 2,
                    "error_message": "Deep ATS analysis is retrying",
                },
            )
            raise self.retry(countdown=30, exc=exc)
        if _deep_job_cancelled(job_id):
            _finish_deep_terminal(
                job_id,
                {"success": False, "job_id": job_id, "cancelled": True},
                "job.cancelled",
                {"stage": "deep_analysis"},
                quota_refund,
            )
            return {"success": False, "job_id": job_id, "cancelled": True}
        _finish_deep_terminal(
            job_id,
            {"success": False, "job_id": job_id, "error": "Deep ATS analysis failed"},
            "job.failed",
            {
                "stage": "deep_analysis",
                "error_code": "internal",
                "error_message": "Deep ATS analysis failed",
                "retryable": False,
            },
            quota_refund,
        )
        return {"success": False, "job_id": job_id, "error": "Deep ATS analysis failed"}


# ------------------------------------------------------------------ #
#  Layer 3 — Background Resume Embedding Task                        #
# ------------------------------------------------------------------ #


async def _async_embed_resume(resume_id: str, latex_content: str, session_factory=None) -> None:
    """Async implementation: extract text -> embed -> store in DB.

    Builds and disposes its own engine, because the caller drives this through
    ``asyncio.run()`` once per task. asyncpg connections bind to the loop that
    created them, so borrowing the shared module-global engine hands the next
    task a connection belonging to a loop that has already closed — which
    surfaces as "Event loop is closed" on a later, unrelated embed. Every other
    worker was migrated to this shape (see auto_save_worker._do_auto_save); this
    one was missed.

    *session_factory* is for dependency injection in tests; when None an engine
    is created from DATABASE_URL and disposed in the finally.
    """
    from ..core.disposable_cache import disposable_cache
    from ..services.embedding_service import embedding_service

    engine = None
    if session_factory is None:
        import os

        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from ..utils.db_url import normalize_database_url

        raw_url = os.environ.get("DATABASE_URL", "")
        if not raw_url:
            logger.warning("DATABASE_URL not set — cannot embed resume %s", resume_id)
            return
        engine = create_async_engine(normalize_database_url(raw_url), echo=False)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with disposable_cache.isolated(), session_factory() as db:
            await embedding_service.embed_resume(resume_id, latex_content, db)
    finally:
        if engine is not None:
            await engine.dispose()


@celery_app.task(
    bind=True,
    name="app.workers.ats_worker.embed_resume_task",
    queue="ats",
    max_retries=2,
    default_retry_delay=60,
    priority=1,
)
def embed_resume_task(
    self,
    resume_id: str,
    latex_content: str,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Fire-and-forget task to compute and store the embedding for a resume.
    Priority=1 (low) so it doesn't compete with interactive tasks.
    """
    if not settings.OPENAI_API_KEY:
        return {"skipped": True, "reason": "no_api_key"}

    try:
        asyncio.run(_async_embed_resume(resume_id, latex_content))
        return {"success": True, "resume_id": resume_id}
    except Exception as exc:
        logger.error("embed_resume_task failed for %s", resume_id, extra={"error_type": type(exc).__name__})
        if self.request.retries < self.max_retries:
            raise self.retry(countdown=60, exc=exc)
        return {"success": False, "resume_id": resume_id, "error": "Resume embedding failed"}


# ------------------------------------------------------------------ #
#  Submit helpers for tasks without existing wrappers                 #
# ------------------------------------------------------------------ #


def submit_deep_analyze_ats(
    latex_content: str,
    job_id: str,
    job_description: Optional[str] = None,
    api_key: Optional[str] = None,
    industry_override: Optional[str] = None,
    metadata: Optional[Dict] = None,
    quota_refund: Optional[Dict[str, Any]] = None,
) -> str:
    """Enqueue deep_analyze_ats_task (Celery) or Modal."""
    import os

    from ..services.entitlement_service import entitlement_service

    if not entitlement_service.sync_has_feature("d19", "free", user_id=(metadata or {}).get("user_id")):
        industry_override = "generic"
    if os.environ.get("DEPLOY_TARGET") == "modal":
        from ..core.modal_dispatch import spawn

        spawn(
            "run_deep_analyze_task",
            {
                "latex_content": latex_content,
                "job_id": job_id,
                "job_description": job_description,
                "api_key": api_key,
                "industry_override": industry_override,
                "metadata": metadata,
                "quota_refund": quota_refund,
            },
        )
        logger.info(f"Modal spawn: deep ATS analysis for job {job_id}")
        return job_id

    deep_analyze_ats_task.apply_async(
        kwargs={
            "latex_content": latex_content,
            "job_id": job_id,
            "job_description": job_description,
            "api_key": api_key,
            "industry_override": industry_override,
            "metadata": metadata,
            "quota_refund": quota_refund,
        },
        queue="ats",
        task_id=job_id,
    )
    logger.info(f"Submitted deep ATS analysis for job {job_id}")
    return job_id


def submit_embed_resume(
    resume_id: str,
    latex_content: str,
    user_id: Optional[str] = None,
) -> None:
    """Enqueue embed_resume_task (Celery) or Modal. Fire-and-forget."""
    import os

    if os.environ.get("DEPLOY_TARGET") == "modal":
        from ..core.modal_dispatch import spawn

        spawn(
            "run_embed_resume_task",
            {
                "resume_id": resume_id,
                "latex_content": latex_content,
                "user_id": user_id,
            },
        )
        return

    embed_resume_task.apply_async(
        kwargs={"resume_id": resume_id, "latex_content": latex_content, "user_id": user_id},
        queue="ats",
        priority=1,
    )
