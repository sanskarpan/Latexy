"""
Document conversion worker — converts parsed resume content to LaTeX using LLM.

Receives pre-extracted structured data (ParsedResume.to_dict()) so the
expensive I/O (file reading, parsing) happens synchronously in the API layer,
while only the LLM call runs async in the worker.
"""
import os
import time
import uuid
from typing import Any, Dict, Optional

import openai

from ..core.celery_app import celery_app, get_task_priority
from ..core.config import settings
from ..core.logging import get_logger
from ..core.openai_origin import resolve_openai_base_url
from ..services.document_converter_service import document_converter_service
from ..services.llm_attempt_recording import (
    classify_exception,
    provider_type_for_base_url,
    record_llm_attempt_best_effort,
    response_token_usage,
)
from ..services.llm_model_params import completion_parameter_kwargs
from ..services.prompt_registry import DOCUMENT_CONVERSION
from ..workers.event_publisher import (
    get_worker_redis,
    is_cancelled,
    publish_event,
    publish_job_result,
)
from ..workers.job_lifecycle import admit_worker, clear_current_owner, stop_lease_heartbeat
from ..workers.quota_refund import clear_quota_refund_receipt, refund_quota_once

logger = get_logger(__name__)


@celery_app.task(
    bind=True,
    name="app.workers.converter_worker.convert_document_task",
    # Provider requests have no paid-stage replay ledger on this legacy path.
    # Retrying an accepted/ambiguous call can bill twice, and an eager Modal
    # Retry can leave the client processing without a terminal result.
    max_retries=0,
    time_limit=120,
    soft_time_limit=100,
)
def convert_document_task(
    self,
    extracted_data: Dict,
    source_format: str,
    job_id: Optional[str] = None,
    user_id: Optional[str] = None,
    user_api_key: Optional[str] = None,
    source_hint: Optional[str] = None,
    source_platform: Optional[str] = None,
    metadata: Optional[Dict] = None,
    quota_refund: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Convert parsed resume data using the configured platform model or OpenAI BYOK.

    Publishes:
      job.started    — when worker picks up the task
      job.progress   — at 15%, 40%, 90%
      job.completed  — when conversion is done (includes latex_content)
      job.failed     — on any error
    """
    if job_id is None:
        job_id = str(uuid.uuid4())

    task_id = self.request.id
    worker_id = f"converter-{task_id}"
    logger.info(f"Converter task {task_id} starting for job {job_id}, format={source_format}")

    lifecycle_owner = f"{worker_id}:{uuid.uuid4()}"
    owner_admitted = False
    if not admit_worker(get_worker_redis(), job_id, lifecycle_owner, quota_refund, user_id):
        # Do not refund a duplicate delivery while the admitted owner may
        # still be running; cleanup or that owner owns reconciliation.
        return {
            "success": False,
            "job_id": job_id,
            "error": "Job ownership unavailable",
        }
    owner_admitted = True

    def _release_owner() -> None:
        if owner_admitted:
            stop_lease_heartbeat(job_id)
            clear_current_owner(job_id)

    def _refund() -> None:
        if quota_refund:
            refund_quota_once(job_id, quota_refund, expected_dimension="ai_assists")

    def _terminal(
        result: Dict[str, Any],
        event_type: str,
        event_payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        try:
            stored = publish_job_result(job_id, result)
        except Exception:
            # Keep the admission capability for one idempotent retry. A
            # transport failure can occur after the durable arbiter committed;
            # retrying the exact same canonical payload is accepted by the
            # arbiter. Releasing ownership first would make the enclosing
            # handler's retry ownerless and leave the job processing until
            # cleanup.
            try:
                stored = publish_job_result(job_id, result)
            except Exception:
                _release_owner()
                raise
        if not stored:
            _release_owner()
            return result
        try:
            entry_id = publish_event(job_id, event_type, event_payload)
            if result.get("success") is True:
                if entry_id and quota_refund:
                    clear_quota_refund_receipt(job_id)
        except Exception as exc:
            if result.get("success") is True:
                raise
            # The canonical terminal result is already accepted. A stream
            # transport failure cannot authorize a second result/provider
            # attempt or suppress the failed job's refund.
            logger.warning("Converter terminal event delivery failed", extra={"error_type": type(exc).__name__})
        finally:
            try:
                if result.get("success") is not True:
                    _refund()
            finally:
                _release_owner()
        return result

    api_key = user_api_key or settings.OPENAI_API_KEY

    if not api_key:
        return _terminal(
            {"success": False, "job_id": job_id, "error": "No OpenAI API key configured"},
            "job.failed",
            {
                "stage": "document_conversion",
                "error_code": "no_api_key",
                "error_message": "No OpenAI API key configured. Add one via BYOK settings.",
                "retryable": False,
            },
        )

    try:
        publish_event(job_id, "job.started", {
            "worker_id": worker_id,
            "stage": "document_conversion",
        })
        publish_event(job_id, "job.progress", {
            "percent": 15,
            "stage": "document_conversion",
            "message": "Analyzing document structure",
        })

        messages = document_converter_service.build_conversion_prompt(
            extracted_data, source_format, source_hint=source_hint,
            source_platform=source_platform,
        )

        publish_event(job_id, "job.progress", {
            "percent": 40,
            "stage": "document_conversion",
            "message": f"Generating LaTeX from {source_format.upper()} content",
        })

        start_time = time.time()
        platform_key = not user_api_key
        # Explicit origins keep an OpenAI BYOK key away from a platform proxy,
        # including when OPENAI_BASE_URL is also set in the process environment.
        base_url = resolve_openai_base_url(api_key, platform_key=platform_key)
        provider = provider_type_for_base_url(base_url, default="openai")
        model = settings.OPENAI_MODEL if platform_key else "gpt-4o-mini"
        attempt_identity = {
            "provider": provider,
            "model": model,
            "feature": "document_conversion",
            "plan": "unknown",
            "requested_provider": provider,
            "requested_model": model,
            "fallback_reason": "none",
            "prompt_id": DOCUMENT_CONVERSION.prompt_id,
            "prompt_version": DOCUMENT_CONVERSION.prompt_version,
        }
        client = openai.OpenAI(api_key=api_key, base_url=base_url, timeout=60.0, max_retries=0)
        attempt_started = time.perf_counter()
        try:
            response = client.chat.completions.create(
                model=model,
                messages=messages,
                **completion_parameter_kwargs(model, max_tokens=4096, temperature=0.2),
            )
        except BaseException as exc:
            status, error_class, _ = classify_exception(exc)
            record_llm_attempt_best_effort(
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
        record_llm_attempt_best_effort(
            **attempt_identity,
            attempt_number=1,
            status="success",
            retry_reason="none",
            latency_ms=(time.perf_counter() - attempt_started) * 1000,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

        raw_latex = response.choices[0].message.content or ""
        latex_content = document_converter_service.clean_latex_output(raw_latex)
        conversion_time = time.time() - start_time
        tokens_used = response.usage.total_tokens if response.usage else 0

        is_valid, validation_error = document_converter_service.validate_latex_output(latex_content)
        if not is_valid:
            logger.warning(f"LLM returned invalid LaTeX for job {job_id}: {validation_error}")
            return _terminal(
                {"success": False, "job_id": job_id, "error": validation_error},
                "job.failed",
                {
                    "stage": "document_conversion",
                    "error_code": "invalid_latex",
                    "error_message": f"Generated LaTeX is invalid: {validation_error}",
                    "retryable": False,
                },
            )

        publish_event(job_id, "job.progress", {
            "percent": 90,
            "stage": "document_conversion",
            "message": "Finalizing LaTeX output",
        })

        result = {
            "success": True,
            "job_id": job_id,
            "latex_content": latex_content,
            "source_format": source_format,
            "conversion_time": conversion_time,
            "tokens_used": tokens_used,
        }
        if is_cancelled(job_id):
            return _terminal(
                {"success": False, "job_id": job_id, "cancelled": True},
                "job.cancelled",
                {"stage": "document_conversion"},
            )
        if not publish_job_result(job_id, result):
            _release_owner()
            return {"success": False, "job_id": job_id, "error": "Job ownership expired"}
        # Do NOT re-emit latex_content here — it's already persisted via publish_job_result.
        # The client fetches it from /jobs/{job_id}/result after seeing job.completed.
        entry_id = publish_event(job_id, "job.completed", {
            "source_format": source_format,
            "conversion_time": conversion_time,
            "tokens_used": tokens_used,
        })
        if quota_refund and not entry_id:
            _release_owner()
            return {"success": False, "job_id": job_id, "error": "Job ownership expired"}
        if quota_refund:
            clear_quota_refund_receipt(job_id)
        _release_owner()
        logger.info(
            f"Converter task {task_id} succeeded for job {job_id} "
            f"({tokens_used} tokens, {conversion_time:.1f}s)"
        )
        return result

    except openai.OpenAIError as exc:
        logger.error("OpenAI error in converter task %s", task_id, extra={"error_type": type(exc).__name__})
        return _terminal(
            {"success": False, "job_id": job_id, "error": "Conversion failed"},
            "job.failed",
            {
                "stage": "document_conversion",
                "error_code": "llm_error",
                "error_message": "Document conversion provider request failed",
                "retryable": False,
            },
        )

    except Exception as exc:
        # Re-raise Celery's own Retry sentinel so it isn't swallowed as an "internal" failure
        from celery.exceptions import Retry
        if isinstance(exc, Retry):
            _release_owner()
            raise
        logger.error("Converter task %s raised", task_id, extra={"error_type": type(exc).__name__})
        return _terminal(
            {"success": False, "job_id": job_id, "error": "Conversion failed"},
            "job.failed",
            {
                "stage": "document_conversion",
                "error_code": "internal",
                "error_message": "Document conversion failed",
                "retryable": False,
            },
        )

    except BaseException:
        # Celery/provider cancellation may bypass ``Exception`` handlers.
        _release_owner()
        raise


# ─── Submission helper ────────────────────────────────────────────────────────

def submit_document_conversion(
    extracted_data: Dict,
    source_format: str,
    job_id: str,
    user_id: Optional[str] = None,
    user_api_key: Optional[str] = None,
    source_hint: Optional[str] = None,
    source_platform: Optional[str] = None,
    priority: Optional[int] = None,
    metadata: Optional[Dict] = None,
    quota_refund: Optional[Dict[str, Any]] = None,
) -> str:
    """Enqueue convert_document_task on the llm queue."""
    if priority is None:
        priority = get_task_priority("free")

    # See submit_cover_letter_generation: no Celery consumer exists on Modal.
    # #951 added a quota charge to this path, so a silent drop here bills the
    # user for a conversion that never happens.
    if os.environ.get("DEPLOY_TARGET") == "modal":
        from ..core.modal_dispatch import spawn
        spawn("run_document_conversion_task", {
            "extracted_data": extracted_data,
            "source_format": source_format,
            "job_id": job_id,
            "user_id": user_id,
            "user_api_key": user_api_key,
            "source_hint": source_hint,
            "source_platform": source_platform,
            "metadata": metadata,
            "quota_refund": quota_refund,
        })
        logger.info(f"Dispatched document conversion to Modal for job {job_id}")
        return job_id

    convert_document_task.apply_async(
        kwargs={
            "extracted_data": extracted_data,
            "source_format": source_format,
            "job_id": job_id,
            "user_id": user_id,
            "user_api_key": user_api_key,
            "source_hint": source_hint,
            "source_platform": source_platform,
            "metadata": metadata,
            "quota_refund": quota_refund,
        },
        priority=priority,
        queue="llm",
    )
    logger.info(f"Submitted document conversion for job {job_id} (format={source_format})")
    return job_id
