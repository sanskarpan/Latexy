"""
Cover letter generation worker — streams LaTeX cover letter via OpenAI.

Mirrors llm_worker.py patterns: synchronous OpenAI client with stream=True,
publishes llm.token events for each delta. Runs on the 'llm' queue.
"""

import asyncio
import os
import re
import time
import uuid
from typing import Any, Dict, Optional

import openai
from celery.exceptions import SoftTimeLimitExceeded

from ..core.celery_app import celery_app, get_task_priority
from ..core.config import settings
from ..core.logging import get_logger
from ..core.openai_origin import resolve_openai_base_url
from ..services.document_converter_service import document_converter_service
from ..services.llm_attempt_recording import (
    provider_type_for_base_url,
    record_llm_attempt_best_effort,
)
from ..services.llm_model_params import completion_parameter_kwargs
from ..services.prompt_registry import COVER_LETTER
from ..workers.event_publisher import (
    get_worker_redis,
    is_cancelled,
    publish_event,
    publish_job_result,
)
from ..workers.job_lifecycle import admit_worker, lifecycle_key
from ..workers.quota_refund import clear_quota_refund_receipt, refund_quota_once
from .delimiter_stream import DelimitedStreamFilter

logger = get_logger(__name__)

# Delimiter used to extract LaTeX from LLM output
_LATEX_RE = re.compile(r"<<<LATEX>>>(.*?)<<<END_LATEX>>>", re.DOTALL)


def _build_cover_letter_prompt(
    resume_latex: str,
    job_description: str,
    company_name: Optional[str],
    role_title: Optional[str],
    tone: str,
    length_preference: str,
) -> tuple[str, str]:
    """Build system and user prompts for cover letter generation.

    Returns (system_prompt, user_prompt).
    """
    tone_desc = {
        "formal": "professional and formal",
        "conversational": "warm, approachable, and conversational",
        "enthusiastic": "energetic, passionate, and enthusiastic",
    }.get(tone, "professional and formal")

    length_desc = {
        "3_paragraphs": "3 focused paragraphs",
        "4_paragraphs": "4 paragraphs with more detail",
        "detailed": "5+ paragraphs, comprehensive and detailed",
    }.get(length_preference, "3 focused paragraphs")

    system_prompt = (
        "You are an expert career coach and professional writer. "
        "Generate a cover letter in LaTeX format.\n\n"
        "REQUIREMENTS:\n"
        "- Use the SAME \\documentclass and font packages from the resume preamble "
        "to ensure visual consistency. If the resume uses a custom class, fall back "
        "to \\documentclass[11pt]{article} with matching fonts.\n"
        f"- Tone: {tone_desc}\n"
        f"- Length: {length_desc}\n"
        "- Structure: opening paragraph (interest + hook), body paragraphs "
        "(match skills to job requirements), closing (call to action + next steps)\n"
        "- Include: date, company address block if company name is given, "
        "salutation (use \"Hiring Manager\" if name unknown), signature block\n"
        "- Do NOT include: generic filler phrases like \"I am writing to express "
        "interest\", overused clichés, or vague statements\n"
        "- Use specific achievements and skills from the resume to demonstrate fit\n"
        "- The LaTeX must compile with pdflatex without errors\n"
        "- Output the COMPLETE LaTeX document wrapped in <<<LATEX>>> and "
        "<<<END_LATEX>>> delimiters. No explanations outside the delimiters."
    )

    company_line = f"Company: {company_name}\n" if company_name else ""
    role_line = f"Role: {role_title}\n" if role_title else ""

    user_prompt = (
        f"Generate a cover letter based on the following:\n\n"
        f"--- RESUME (LaTeX) ---\n{resume_latex}\n--- END RESUME ---\n\n"
        f"--- JOB DESCRIPTION ---\n{job_description}\n--- END JOB DESCRIPTION ---\n\n"
        f"{company_line}{role_line}"
        f"Tone: {tone}\n"
        f"Length: {length_preference}\n\n"
        "Wrap the complete LaTeX document in <<<LATEX>>> ... <<<END_LATEX>>> delimiters."
    )

    return system_prompt, user_prompt


@celery_app.task(
    bind=True,
    name="app.workers.cover_letter_worker.generate_cover_letter_task",
    max_retries=2,
    default_retry_delay=120,
    time_limit=180,
    soft_time_limit=150,
    queue="llm",
)
def generate_cover_letter_task(
    self,
    resume_latex: str,
    job_description: str,
    job_id: Optional[str] = None,
    user_id: Optional[str] = None,
    cover_letter_id: Optional[str] = None,
    company_name: Optional[str] = None,
    role_title: Optional[str] = None,
    tone: str = "formal",
    length_preference: str = "3_paragraphs",
    user_api_key: Optional[str] = None,
    user_plan: str = "free",
    model: Optional[str] = None,
    quota_refund: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Generate a cover letter using OpenAI with live token streaming.

    Publishes:
      job.started    — when worker picks up the task
      job.progress   — preparation steps
      llm.token      — every streamed token delta
      llm.complete   — full assembled LaTeX content
      job.completed  — when generation is done
      job.failed     — on any error
    """
    if job_id is None:
        job_id = str(uuid.uuid4())

    task_id = self.request.id
    worker_id = f"cover-letter-{task_id}"
    logger.info(f"Cover letter task {task_id} starting for job {job_id}")

    lifecycle_owner = f"{worker_id}:{uuid.uuid4()}"
    queue_redis = get_worker_redis()
    if not admit_worker(queue_redis, job_id, lifecycle_owner, quota_refund, user_id):
        # A duplicate delivery or cleanup fence owns the terminal decision.
        # Never refund here: the admitted owner may still be running.
        return {
            "success": False,
            "job_id": job_id,
            "error": "Job ownership unavailable",
        }

    def _finish_terminal(
        result: Dict[str, Any],
        event_type: str,
        event_payload: Dict[str, Any],
        content_payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Fence result/event ordering before refunding a metered job."""
        if not publish_job_result(job_id, result):
            if result.get("success"):
                return {
                    "success": False,
                    "job_id": job_id,
                    "error": "Job ownership expired",
                }
            return result
        if content_payload is not None and result.get("success") is True:
            # publish_job_result has already won the durable/lifecycle fence.
            # The Redis publisher permits this auxiliary event only for the
            # matching completed owner epoch; a losing attempt cannot leak its
            # final generated content into replay.
            publish_event(job_id, "llm.complete", content_payload)
        event_id = publish_event(job_id, event_type, event_payload)
        if quota_refund:
            if event_type == "job.completed":
                if event_id:
                    clear_quota_refund_receipt(job_id)
            else:
                # publish_job_result atomically transitioned the lifecycle while
                # this worker still owned its lease, so this refund is fenced.
                refund_quota_once(
                    job_id,
                    quota_refund,
                    expected_dimension="optimizations",
                )
        return result

    api_key = user_api_key or settings.OPENAI_API_KEY

    if not api_key:
        return _finish_terminal(
            {"success": False, "job_id": job_id, "error": "No OpenAI API key configured"},
            "job.failed",
            {
                "stage": "cover_letter_generation",
                "error_code": "llm_error",
                "error_message": "No OpenAI API key configured. Add one via BYOK settings.",
                "retryable": False,
            },
        )

    publish_event(job_id, "job.started", {
        "worker_id": worker_id,
        "stage": "cover_letter_generation",
    })

    attempt_started = time.perf_counter()
    prompt_tokens = 0
    completion_tokens = 0
    # Route only the platform credential through the configured
    # OpenAI-compatible base URL (e.g. Gemini). A BYOK key is always pinned
    # to the official OpenAI endpoint, so the SDK can never inherit the
    # platform proxy from the process environment.
    _use_platform_base = bool(settings.OPENAI_BASE_URL) and not user_api_key
    base_url = resolve_openai_base_url(api_key, platform_key=not user_api_key)
    configured_platform_base = getattr(settings, "OPENAI_BASE_URL", "")
    if (
        not user_api_key
        and isinstance(configured_platform_base, str)
        and configured_platform_base.strip()
    ):
        base_url = configured_platform_base.strip()
    attempt_provider = provider_type_for_base_url(base_url, default="openai")
    requested_provider = attempt_provider
    requested_model = model or settings.OPENAI_MODEL
    model_name = requested_model
    fallback_reason = (
        "model_override"
        if attempt_provider != requested_provider or model_name != requested_model
        else "none"
    )
    attempt_identity = {
        "provider": attempt_provider,
        "requested_provider": requested_provider,
        "requested_model": requested_model,
        "fallback_reason": fallback_reason,
        "prompt_id": COVER_LETTER.prompt_id,
        "prompt_version": COVER_LETTER.prompt_version,
    }
    try:
        publish_event(job_id, "job.progress", {
            "percent": 5,
            "stage": "cover_letter_generation",
            "message": "Building cover letter prompt",
        })

        system_prompt, user_prompt = _build_cover_letter_prompt(
            resume_latex, job_description, company_name, role_title,
            tone, length_preference,
        )

        publish_event(job_id, "job.progress", {
            "percent": 10,
            "stage": "cover_letter_generation",
            "message": "Streaming LLM response",
        })

        attempt_started = time.perf_counter()
        client = openai.OpenAI(
            api_key=api_key,
            base_url=base_url,
        )
        start_time = time.time()
        accumulated = ""
        token_count = 0
        visible_stream = DelimitedStreamFilter()

        create_kwargs: Dict[str, Any] = dict(
            model=model_name,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            **completion_parameter_kwargs(
                model_name,
                max_tokens=settings.OPENAI_MAX_TOKENS,
                temperature=0.7,
            ),
            stream=True,
            stream_options={"include_usage": True},
        )
        # Gemini's OpenAI-compat models "think" by default, consuming the
        # token budget before ever emitting the closing <<<END_LATEX>>>
        # delimiter — confirmed live in production ("LLM output missing
        # <<<LATEX>>> delimiters", cover letter stuck on "Empty Document"
        # forever). Same fix as llm_worker.py / orchestrator.py.
        if _use_platform_base:
            create_kwargs["extra_body"] = {"reasoning_effort": "none"}

        stream = client.chat.completions.create(**create_kwargs)

        tokens_total = 0
        prompt_tokens = 0
        completion_tokens = 0
        for chunk in stream:
            if hasattr(chunk, "usage") and chunk.usage is not None:
                tokens_total = chunk.usage.total_tokens
                prompt_tokens = getattr(chunk.usage, "prompt_tokens", 0) or 0
                completion_tokens = getattr(chunk.usage, "completion_tokens", 0) or 0
                continue

            if not chunk.choices:
                continue

            delta = chunk.choices[0].delta.content
            if delta:
                accumulated += delta
                token_count += 1
                visible_delta = visible_stream.feed(delta)
                if visible_delta:
                    publish_event(job_id, "llm.token", {"token": visible_delta})

                if token_count % 20 == 0 and is_cancelled(job_id):
                    record_llm_attempt_best_effort(
                        **attempt_identity,
                        model=model_name,
                        feature="cover_letter_generation",
                        plan=user_plan,
                        run_id=job_id,
                        attempt_number=self.request.retries + 1,
                        status="cancelled",
                        retry_reason="none",
                        latency_ms=(time.perf_counter() - attempt_started) * 1000,
                        input_tokens=prompt_tokens or None,
                        output_tokens=completion_tokens or None,
                    )
                    return _finish_terminal(
                        {"success": False, "job_id": job_id, "cancelled": True},
                        "job.cancelled",
                        {},
                    )

        generation_time = time.time() - start_time

        # Extract LaTeX from delimiters. Require the delimiters to be present so
        # we never persist raw prose-polluted output as the cover letter body.
        match = _LATEX_RE.search(accumulated)
        if not match:
            logger.warning(f"Cover letter job {job_id}: LLM output missing <<<LATEX>>> delimiters")
            retryable = self.request.retries < self.max_retries
            record_llm_attempt_best_effort(
                **attempt_identity,
                model=model_name,
                feature="cover_letter_generation",
                plan=user_plan,
                run_id=job_id,
                attempt_number=self.request.retries + 1,
                status="error",
                retry_reason="empty_output" if retryable else "none",
                error_class="invalid_response",
                latency_ms=(time.perf_counter() - attempt_started) * 1000,
                input_tokens=prompt_tokens or None,
                output_tokens=completion_tokens or None,
            )
            if retryable:
                publish_event(job_id, "job.failed", {
                    "stage": "cover_letter_generation",
                    "error_code": "invalid_latex",
                    "error_message": "Generated output did not contain a LaTeX document.",
                    "retryable": True,
                })
                publish_event(job_id, "job.retrying", {
                    "stage": "cover_letter_generation",
                    "attempt": self.request.retries + 2,
                    "error_message": "Cover letter generation is retrying",
                })
                raise self.retry(countdown=15)
            return _finish_terminal(
                {"success": False, "job_id": job_id, "error": "Missing LaTeX delimiters"},
                "job.failed",
                {
                    "stage": "cover_letter_generation",
                    "error_code": "invalid_latex",
                    "error_message": "Generated output did not contain a LaTeX document.",
                    "retryable": False,
                },
            )

        cover_letter_latex = match.group(1).strip()

        # Validate the extracted content is a compilable LaTeX document before saving.
        is_valid, validation_error = document_converter_service.validate_latex_output(
            cover_letter_latex
        )
        if not is_valid:
            logger.warning(f"Cover letter job {job_id}: invalid LaTeX — {validation_error}")
            retryable = self.request.retries < self.max_retries
            record_llm_attempt_best_effort(
                **attempt_identity,
                model=model_name,
                feature="cover_letter_generation",
                plan=user_plan,
                run_id=job_id,
                attempt_number=self.request.retries + 1,
                status="error",
                retry_reason="invalid_response" if retryable else "none",
                error_class="invalid_response",
                latency_ms=(time.perf_counter() - attempt_started) * 1000,
                input_tokens=prompt_tokens or None,
                output_tokens=completion_tokens or None,
            )
            if retryable:
                publish_event(job_id, "job.failed", {
                    "stage": "cover_letter_generation",
                    "error_code": "invalid_latex",
                    "error_message": f"Generated LaTeX is invalid: {validation_error}",
                    "retryable": True,
                })
                publish_event(job_id, "job.retrying", {
                    "stage": "cover_letter_generation",
                    "attempt": self.request.retries + 2,
                    "error_message": "Cover letter generation is retrying",
                })
                raise self.retry(countdown=15)
            return _finish_terminal(
                {"success": False, "job_id": job_id, "error": validation_error},
                "job.failed",
                {
                    "stage": "cover_letter_generation",
                    "error_code": "invalid_latex",
                    "error_message": f"Generated LaTeX is invalid: {validation_error}",
                    "retryable": False,
                },
            )

        record_llm_attempt_best_effort(
            **attempt_identity,
            model=model_name,
            feature="cover_letter_generation",
            plan=user_plan,
            run_id=job_id,
            attempt_number=self.request.retries + 1,
            status="success",
            retry_reason="none",
            latency_ms=(time.perf_counter() - attempt_started) * 1000,
            input_tokens=prompt_tokens or None,
            output_tokens=completion_tokens or None,
        )
        result = {
            "success": True,
            "job_id": job_id,
            "cover_letter_latex": cover_letter_latex,
            "cover_letter_id": cover_letter_id,
            "generation_time": generation_time,
            "tokens_used": tokens_total,
        }

        if cover_letter_id:
            # Older direct task invocations can run without an admitted
            # lifecycle row (for example a manually-run non-metered task).
            # Keep that explicit legacy persistence path; every API-dispatched
            # cover-letter job has a lifecycle row and uses the owner-fenced
            # arbiter transaction below.
            lifecycle_exists = queue_redis.exists(lifecycle_key(job_id)) in (1, True, b"1")
            if lifecycle_exists:
                owner_epoch = queue_redis.hget(lifecycle_key(job_id), "epoch")
                if isinstance(owner_epoch, bytes):
                    owner_epoch = owner_epoch.decode("utf-8")
                try:
                    owner_epoch = int(owner_epoch)
                except (TypeError, ValueError):
                    return _finish_terminal(
                        {"success": False, "job_id": job_id, "error": "Job ownership expired"},
                        "job.failed",
                        {"stage": "cover_letter_generation", "error_code": "ownership_expired", "retryable": False},
                    )
                if not _commit_cover_letter_finalization(
                    job_id,
                    lifecycle_owner,
                    owner_epoch,
                    user_id,
                    cover_letter_id,
                    cover_letter_latex,
                    result,
                ):
                    return _finish_terminal(
                        {"success": False, "job_id": job_id, "error": "Cover letter could not be saved"},
                        "job.failed",
                        {"stage": "cover_letter_generation", "error_code": "persistence_failure", "retryable": False},
                    )
            else:
                _save_cover_letter_content(cover_letter_id, cover_letter_latex)

        result = _finish_terminal(
            result,
            "job.completed",
            {
                "pdf_job_id": None,
                "optimization_time": generation_time,
                "tokens_used": tokens_total,
            },
            {
                "full_content": cover_letter_latex,
                "tokens_total": tokens_total,
            },
        )
        logger.info(
            f"Cover letter task {task_id} succeeded for job {job_id} "
            f"({tokens_total} tokens, {generation_time:.1f}s)"
        )
        return result

    except SoftTimeLimitExceeded:
        logger.error(f"Cover letter task {task_id} exceeded soft time limit for job {job_id}")
        record_llm_attempt_best_effort(
            **attempt_identity,
            model=model_name,
            feature="cover_letter_generation",
            plan=user_plan,
            run_id=job_id,
            attempt_number=self.request.retries + 1,
            status="timeout",
            retry_reason="none",
            latency_ms=(time.perf_counter() - attempt_started) * 1000,
        )
        return _finish_terminal(
            {"success": False, "job_id": job_id, "error": "Task exceeded time limit"},
            "job.failed",
            {
                "stage": "cover_letter_generation",
                "error_code": "timeout",
                "error_message": "Task exceeded time limit",
                "retryable": False,
            },
        )

    except Exception as exc:
        # Re-raise Celery's own Retry sentinel so it isn't swallowed as an
        # "internal" failure and double-published as job.failed.
        from celery.exceptions import Retry
        if isinstance(exc, Retry):
            raise
        logger.error("Cover letter task %s raised", task_id, extra={"error_type": type(exc).__name__})
        is_rate_limit = "rate limit" in str(exc).lower()
        has_retries_left = self.request.retries < self.max_retries
        retryable = has_retries_left
        record_llm_attempt_best_effort(
            **attempt_identity,
            model=model_name,
            feature="cover_letter_generation",
            plan=user_plan,
            run_id=job_id,
            attempt_number=self.request.retries + 1,
            status="error",
            retry_reason=None if has_retries_left else "none",
            latency_ms=(time.perf_counter() - attempt_started) * 1000,
            exc=exc,
            input_tokens=prompt_tokens or None,
            output_tokens=completion_tokens or None,
        )
        if has_retries_left:
            publish_event(job_id, "job.failed", {
                "stage": "cover_letter_generation",
                "error_code": "llm_error",
                "error_message": "Cover letter generation failed",
                "retryable": True,
            })
            publish_event(job_id, "job.retrying", {
                "stage": "cover_letter_generation",
                "attempt": self.request.retries + 2,
                "error_message": "Cover letter generation is retrying",
            })
            if is_rate_limit:
                backoff = 30 * (2 ** self.request.retries)
                raise self.retry(exc=exc, countdown=backoff)
            raise self.retry(countdown=120, exc=exc)
        return _finish_terminal(
            {"success": False, "job_id": job_id, "error": "Cover letter generation failed"},
            "job.failed",
            {
                "stage": "cover_letter_generation",
                "error_code": "llm_error",
                "error_message": "Cover letter generation failed",
                "retryable": False,
            },
        )


def _save_cover_letter_content(cover_letter_id: str, latex_content: str) -> None:
    """Save generated LaTeX content to cover_letters table (sync DB call from worker)."""
    import asyncio

    asyncio.run(_async_save_cover_letter(cover_letter_id, latex_content))


def _commit_cover_letter_finalization(
    job_id: str,
    lifecycle_owner: str,
    owner_epoch: int,
    user_id: Optional[str],
    cover_letter_id: str,
    latex_content: str,
    result_payload: Dict[str, Any],
) -> bool:
    """Apply CoverLetter content and terminal arbiter state atomically."""

    async def _commit() -> bool:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        from ..core.config import settings
        from ..utils.db_url import normalize_database_url
        from .finalization_arbiter import FinalizationOutcome, commit_success

        engine = create_async_engine(normalize_database_url(settings.DATABASE_URL), poolclass=NullPool)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                outcome = await commit_success(
                    session,
                    job_id=job_id,
                    owner_token=lifecycle_owner,
                    owner_epoch=owner_epoch,
                    result_payload=result_payload,
                    cover_letter_id=cover_letter_id,
                    cover_letter_user_id=user_id,
                    cover_letter_content=latex_content,
                )
                await session.commit()
                return outcome in {FinalizationOutcome.ACCEPTED, FinalizationOutcome.ALREADY_COMPLETED}
        finally:
            await engine.dispose()

    try:
        return bool(asyncio.run(_commit()))
    except Exception:
        logger.warning(
            "Durable cover letter finalization failed for %s",
            job_id,
            extra={"error_type": "database"},
        )
        return False


async def _async_save_cover_letter(cover_letter_id: str, latex_content: str) -> None:
    """Async helper to update cover letter record with generated content."""
    import os

    from sqlalchemy import update
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from ..database.models import CoverLetter
    from ..utils.db_url import normalize_database_url

    raw_url = os.environ.get("DATABASE_URL", "")
    if not raw_url:
        logger.warning("DATABASE_URL not set — cannot save cover letter content")
        return

    db_url = normalize_database_url(raw_url)
    engine = create_async_engine(db_url, echo=False)
    try:
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        async with session_factory() as session:
            await session.execute(
                update(CoverLetter)
                .where(CoverLetter.id == cover_letter_id)
                .values(latex_content=latex_content)
            )
            await session.commit()
    finally:
        await engine.dispose()


# ------------------------------------------------------------------ #
#  Submission helper                                                   #
# ------------------------------------------------------------------ #

def submit_cover_letter_generation(
    resume_latex: str,
    job_description: str,
    job_id: str,
    user_id: Optional[str] = None,
    cover_letter_id: Optional[str] = None,
    company_name: Optional[str] = None,
    role_title: Optional[str] = None,
    tone: str = "formal",
    length_preference: str = "3_paragraphs",
    user_api_key: Optional[str] = None,
    user_plan: str = "free",
    model: Optional[str] = None,
    quota_refund: Optional[Dict[str, Any]] = None,
) -> str:
    """Enqueue generate_cover_letter_task on the llm queue."""
    priority = get_task_priority(user_plan)

    # On Modal there is no Celery worker consuming the llm queue, so an
    # unconditional apply_async() hands back a job id for work nothing will ever
    # run — and since the route now charges for it, the user is billed for it too.
    if os.environ.get("DEPLOY_TARGET") == "modal":
        from ..core.modal_dispatch import spawn
        spawn("run_cover_letter_task", {
            "resume_latex": resume_latex,
            "job_description": job_description,
            "job_id": job_id,
            "user_id": user_id,
            "cover_letter_id": cover_letter_id,
            "company_name": company_name,
            "role_title": role_title,
            "tone": tone,
            "length_preference": length_preference,
            "user_api_key": user_api_key,
            "user_plan": user_plan,
            "model": model,
            "quota_refund": quota_refund,
        })
        logger.info(f"Dispatched cover letter generation to Modal for job {job_id}")
        return job_id

    generate_cover_letter_task.apply_async(
        args=[resume_latex, job_description],
        kwargs={
            "job_id": job_id,
            "user_id": user_id,
            "cover_letter_id": cover_letter_id,
            "company_name": company_name,
            "role_title": role_title,
            "tone": tone,
            "length_preference": length_preference,
            "user_api_key": user_api_key,
            "user_plan": user_plan,
            "model": model,
            "quota_refund": quota_refund,
        },
        priority=priority,
        queue="llm",
    )
    logger.info(f"Submitted cover letter generation for job {job_id}")
    return job_id
