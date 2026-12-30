"""
LLM optimization worker — event-driven rebuild with OpenAI token streaming.

Uses the synchronous openai.OpenAI client (not AsyncOpenAI) with
stream=True so each token is published immediately as an llm.token
event.  Zero asyncio — all Redis I/O goes through event_publisher.
"""

import time
import uuid
from typing import Any, Dict, Optional

import openai
from celery.exceptions import SoftTimeLimitExceeded

from ..core.celery_app import celery_app, get_task_priority
from ..core.config import settings
from ..core.logging import get_logger
from ..core.observability import record_llm_call
from ..core.openai_origin import resolve_openai_base_url
from ..core.tracing import traced
from ..services.llm_attempt_recording import (
    models_match,
    provider_type_for_base_url,
    record_llm_attempt_best_effort,
)
from ..services.llm_error_taxonomy import (
    ERROR_OUTPUT_INVALID,
    PROVIDER_MAX_ATTEMPTS,
    PROVIDER_RETRY_BUDGET_SECONDS,
    ProviderFailure,
    classify_provider_exception,
    retry_delay_seconds,
    telemetry_error_class,
)
from ..services.llm_model_params import completion_parameter_kwargs
from ..services.llm_service import llm_service, parse_delimited_optimization
from ..services.prompt_registry import RESUME_OPTIMIZATION
from ..workers.event_publisher import get_worker_redis, is_cancelled, publish_event, publish_job_result
from ..workers.job_lifecycle import admit_worker
from ..workers.quota_refund import clear_quota_refund_receipt, refund_quota_once
from .buffered_events import BufferedEventPublisher
from .delimiter_stream import DelimitedStreamFilter

logger = get_logger(__name__)


def _refund_optimization_quota_once(
    job_id: str, quota_refund: Optional[Dict[str, Any]]
) -> bool:
    """Return an optimization unit exactly once for a terminal failed job."""
    return refund_quota_once(
        job_id,
        quota_refund,
        expected_dimension="optimizations",
    )


@celery_app.task(
    bind=True,
    name="app.workers.llm_worker.optimize_resume_task",
    # Provider attempts are retried inside this invocation with a bounded,
    # jittered deadline. A Celery-level retry would replay an already-accepted
    # provider call, emit a second terminal failure, and refund outside the
    # single-use quota marker's observable window.
    max_retries=0,
    time_limit=180,
    soft_time_limit=150,
)
def optimize_resume_task(
    self,
    latex_content: str,
    job_description: Optional[str] = None,
    job_id: Optional[str] = None,
    user_id: Optional[str] = None,
    user_plan: str = "free",
    optimization_level: str = "balanced",
    user_api_key: Optional[str] = None,
    metadata: Optional[Dict] = None,
    model: Optional[str] = None,
    quota_refund: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Optimize a LaTeX resume using OpenAI with live token streaming.

    Publishes:
      job.started    — when worker picks up the task
      job.progress   — preparation steps
      llm.token      — every streamed token delta
      llm.complete   — full assembled content + total token count
      job.completed  — when optimization is done
      job.failed     — on any error
    """
    if job_id is None:
        job_id = str(uuid.uuid4())

    task_id = self.request.id
    worker_id = f"llm-{task_id}"
    logger.info(f"LLM task {task_id} starting for job {job_id}")

    lifecycle_owner = f"{worker_id}:{uuid.uuid4()}"
    queue_redis = get_worker_redis()
    if not admit_worker(queue_redis, job_id, lifecycle_owner, quota_refund, user_id):
        # A cleanup fence or a competing delivery owns the terminal decision.
        # Never publish a result that could overwrite it.
        return {
            "success": False,
            "job_id": job_id,
            "error": "Job ownership unavailable",
        }

    api_key = user_api_key or settings.OPENAI_API_KEY

    def _terminal_failure(result: Dict[str, Any], event_payload: Dict[str, Any]) -> Dict[str, Any]:
        """Publish exactly one fenced terminal result, then refund once.

        The canonical result write is the ownership decision: a duplicate
        delivery or a losing owner gets ``False`` and must not emit another
        terminal event or refund. Once accepted, the refund runs even when the
        event transport fails, because the durable failure is already final.
        """
        try:
            accepted = publish_job_result(job_id, result)
        except Exception as exc:
            # A transport failure can happen after the durable arbiter
            # committed. Retry the exact same canonical payload once while the
            # invocation still owns its admission capability.
            logger.warning(
                "[%s] terminal result write failed; retrying once",
                job_id,
                extra={"error_type": type(exc).__name__},
            )
            try:
                accepted = publish_job_result(job_id, result)
            except Exception:
                accepted = False
        if not accepted:
            return result

        event_type = "job.cancelled" if result.get("cancelled") else "job.failed"
        try:
            publish_event(job_id, event_type, event_payload)
        except Exception as exc:
            logger.warning(
                "[%s] terminal event delivery failed",
                job_id,
                extra={"error_type": type(exc).__name__},
            )
        finally:
            _refund_optimization_quota_once(job_id, quota_refund)
        return result

    def _provider_failure_result(failure: ProviderFailure) -> Dict[str, Any]:
        """Return the persisted typed failure payload for a provider error."""
        return {
            "success": False,
            "job_id": job_id,
            **failure.result_fields(),
        }

    # Validate API key BEFORE publishing job.started to avoid a confusing
    # started → immediately-failed event sequence on the frontend.
    if not api_key:
        result = {
            "success": False,
            "job_id": job_id,
            "error": "No OpenAI API key configured",
        }
        return _terminal_failure(result, {
            "stage": "llm_optimization",
            "error_code": "llm_error",
            "error_class": "unknown",
            "error_message": "No OpenAI API key configured. Add one via BYOK settings.",
            "retryable": False,
        })

    # Resolve the configured provider from the credential-aware endpoint once.
    # Platform keys may be routed to a configured OpenAI-compatible provider
    # (for example Gemini via OPENAI_BASE_URL); BYOK keys stay on OpenAI.
    resolved_base_url = resolve_openai_base_url(api_key, platform_key=not user_api_key)
    configured_platform_base = getattr(settings, "OPENAI_BASE_URL", "")
    if (
        not user_api_key
        and isinstance(configured_platform_base, str)
        and configured_platform_base.strip()
    ):
        resolved_base_url = configured_platform_base.strip()
    configured_provider = provider_type_for_base_url(resolved_base_url, default="openai")

    publish_event(job_id, "job.started", {
        "worker_id": worker_id,
        "stage": "llm_optimization",
    })

    # Provider TYPE + model for metrics/spans. This worker talks to the OpenAI
    # streaming client directly (BYOK provider routing lives elsewhere).
    provider = configured_provider
    requested_provider = configured_provider
    requested_model = model or settings.OPENAI_MODEL
    model_name = requested_model
    attempt_provider = configured_provider
    fallback_reason = "none"
    attempt_identity = {
        "provider": attempt_provider,
        "requested_provider": requested_provider,
        "requested_model": requested_model,
        "fallback_reason": fallback_reason,
        "prompt_id": RESUME_OPTIMIZATION.prompt_id,
        "prompt_version": RESUME_OPTIMIZATION.prompt_version,
    }

    prompt_build_seconds: float | None = None
    provider_call_seconds: float | None = None
    total_start = time.perf_counter()
    current_attempt_number = 1
    provider_call_counter = 0
    current_attempt_started = total_start

    start_time = time.time()
    if getattr(settings, "RESUME_COMPACT_PATCHES_ENABLED", False) is True:
        from ..services.resume_engine.document import project_literal_bullets
        from ..services.resume_engine.optimizer import optimize_snapshot
        from ..services.resume_engine.patches import CompactOptimizationCancelled, CompactOptimizationError

        snapshot = project_literal_bullets(latex_content)
        if snapshot.nodes and len(snapshot.nodes) <= 24:
            platform_base = bool(settings.OPENAI_BASE_URL) and not user_api_key
            effective_model = model or (
                settings.OPENAI_MODEL if platform_base or not settings.OPENAI_BASE_URL else "gpt-4o-mini"
            )
            compact_base_url = resolved_base_url
            compact_provider = provider_type_for_base_url(compact_base_url, default="openai")
            compact_fallback_reason = (
                "model_override"
                if compact_provider != requested_provider
                or not models_match(effective_model, requested_model)
                else "none"
            )
            publish_event(job_id, "job.progress", {
                "percent": 10, "stage": "llm_optimization", "message": "Reviewing supported resume bullets",
            })
            try:
                compact = optimize_snapshot(
                    snapshot, client_factory=openai.OpenAI, api_key=api_key, model=effective_model,
                    base_url=compact_base_url,
                    count_tokens=llm_service.count_tokens, cancelled=lambda: is_cancelled(job_id),
                    job_description=job_description, direction={"style": optimization_level},
                    telemetry_provider=compact_provider,
                    requested_provider=requested_provider,
                    requested_model=requested_model,
                    fallback_reason=compact_fallback_reason,
                    feature="resume_optimization",
                    plan=user_plan,
                    run_id=job_id,
                )
                if is_cancelled(job_id):
                    raise CompactOptimizationCancelled("Optimization cancelled")
            except CompactOptimizationError as exc:
                result = {"success": False, "job_id": job_id, "error": str(exc),
                          "cancelled": isinstance(exc, CompactOptimizationCancelled)}
                return _terminal_failure(result, {
                    "stage": "llm_optimization", "error_code": "compact_optimization_error",
                    "error_message": str(exc), "retryable": False,
                })
            publish_event(job_id, "llm.complete", {
                "full_content": compact.latex, "tokens_total": compact.tokens,
                "optimization_engine": "literal_patch_v1", "source_revision": compact.source_revision,
            })
            result = {"success": True, "job_id": job_id, "optimized_latex": compact.latex,
                      "changes_made": compact.changes, "optimization_time": compact.duration_seconds,
                      "tokens_used": compact.tokens, "optimization_engine": "literal_patch_v1",
                      "source_revision": compact.source_revision}
            if not publish_job_result(job_id, result):
                return {"success": False, "job_id": job_id, "error": "Job ownership expired"}
            completion = publish_event(job_id, "job.completed", {
                "percent": 100, "pdf_job_id": job_id, "ats_score": None, "ats_details": None,
                "changes_made": compact.changes, "compilation_time": 0.0,
                "optimization_time": compact.duration_seconds, "tokens_used": compact.tokens,
            })
            if quota_refund and completion:
                clear_quota_refund_receipt(job_id)
            return result
    try:
        publish_event(job_id, "job.progress", {
            "percent": 5,
            "stage": "llm_optimization",
            "message": "Building optimization prompt",
        })

        # Build prompt via llm_service helper (pure Python, no I/O)
        prompt_build_start = time.perf_counter()
        with traced("llm.prompt_build", provider=provider, model=model_name):
            keywords = llm_service.extract_keywords_from_job_description(job_description)
            prompt = llm_service._create_optimization_prompt(  # noqa: SLF001
                latex_content, job_description, keywords, optimization_level
            )
        prompt_build_seconds = time.perf_counter() - prompt_build_start

        publish_event(job_id, "job.progress", {
            "percent": 10,
            "stage": "llm_optimization",
            "message": "Streaming LLM response",
        })

        accumulated = ""
        token_count = 0
        prompt_tokens = 0
        completion_tokens = 0
        tokens_total = 0

        provider_call_start = time.perf_counter()
        start_time = time.time()

        # Route the platform key through an OpenAI-compatible base URL when
        # configured (e.g. Gemini); BYOK keys keep native OpenAI unchanged.
        _use_platform_base = bool(settings.OPENAI_BASE_URL) and not user_api_key
        # Explicit origin: a BYOK key is always pinned to api.openai.com and
        # never inherits the platform proxy from the process environment.
        # ``max_retries=0`` keeps the SDK from silently multiplying the
        # bounded retry policy below; every provider attempt is intentional.
        base_url = resolved_base_url
        client = openai.OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=60.0,
            max_retries=0,
        )
        if _use_platform_base:
            model_name = settings.OPENAI_MODEL
        attempt_provider = provider_type_for_base_url(base_url, default="openai")
        fallback_reason = (
            "model_override"
            if attempt_provider != requested_provider
            or not models_match(model_name, requested_model)
            else "none"
        )
        attempt_identity = {
            "provider": attempt_provider,
            "requested_provider": requested_provider,
            "requested_model": requested_model,
            "fallback_reason": fallback_reason,
            "prompt_id": RESUME_OPTIMIZATION.prompt_id,
            "prompt_version": RESUME_OPTIMIZATION.prompt_version,
        }

        # Gemini's OpenAI-compat models "think" by default, consuming the token
        # budget before ever emitting the closing <<<END_LATEX>>> delimiter —
        # confirmed live in production, a real call spent 4,146 tokens and
        # produced zero visible output. reasoning_effort="none" reduces this
        # but does NOT eliminate it (confirmed empirically: it still happens
        # some fraction of the time, non-deterministically) — so on top of
        # disabling it, retry once on a genuinely empty/undelimited response
        # before giving up. Silently returning the unmodified resume as a
        # "success" (the previous behavior) is worse than a clear failure the
        # user can retry.
        MAX_ATTEMPTS = 2
        optimized_latex = latex_content
        changes_made: list[Dict] = []
        current_attempt_started = provider_call_start
        provider_retry_deadline = time.monotonic() + PROVIDER_RETRY_BUDGET_SECONDS
        for attempt in range(1, MAX_ATTEMPTS + 1):
            current_attempt_started = time.perf_counter()
            accumulated = ""
            token_count = 0
            finish_reason: Optional[str] = None
            provider_failure: Optional[ProviderFailure] = None

            # Provider attempts are separate from output-repair attempts. Only
            # transient provider failures consume this bounded retry budget;
            # a deterministic 4xx fails immediately on the first attempt.
            for provider_attempt in range(1, PROVIDER_MAX_ATTEMPTS + 1):
                provider_call_counter += 1
                current_attempt_number = provider_call_counter
                current_attempt_started = time.perf_counter()
                accumulated = ""
                token_count = 0
                tokens_total = 0
                prompt_tokens = 0
                completion_tokens = 0
                finish_reason = None
                visible_stream = DelimitedStreamFilter()
                try:
                    with traced("llm.provider_call", provider=provider, model=model_name, attempt=provider_attempt), BufferedEventPublisher(job_id, publisher=publish_event) as content_events:
                        create_kwargs: Dict[str, Any] = dict(
                            model=model_name,
                            messages=[
                                {
                                    "role": "system",
                                    "content": (
                                        "You are an expert resume optimizer specializing in ATS-friendly "
                                        "LaTeX resumes. You help job seekers optimize their resumes for "
                                        "specific job descriptions while maintaining professional formatting."
                                    ),
                                },
                                {"role": "user", "content": prompt},
                            ],
                            stream=True,
                            stream_options={"include_usage": True},
                            **completion_parameter_kwargs(
                                model_name,
                                max_tokens=settings.OPENAI_MAX_TOKENS,
                                temperature=settings.OPENAI_TEMPERATURE,
                            ),
                        )
                        if _use_platform_base:
                            create_kwargs["extra_body"] = {"reasoning_effort": "none"}

                        stream = client.chat.completions.create(**create_kwargs)

                        for chunk in stream:
                            # Final chunk may carry usage info when stream_options include_usage=True
                            if hasattr(chunk, "usage") and chunk.usage is not None:
                                tokens_total += chunk.usage.total_tokens
                                prompt_tokens = getattr(chunk.usage, "prompt_tokens", 0) or 0
                                completion_tokens += getattr(chunk.usage, "completion_tokens", 0) or 0
                                continue

                            if not chunk.choices:
                                continue

                            choice = chunk.choices[0]
                            reason = getattr(choice, "finish_reason", None)
                            if isinstance(reason, str):
                                finish_reason = reason
                            delta = choice.delta.content
                            if delta:
                                accumulated += delta
                                token_count += 1
                                # Only stream tokens to the client on the attempt that
                                # actually pans out is unknowable in advance, so the
                                # first attempt's tokens are shown live as normal; a
                                # retry (rare) republishes from scratch below.
                                visible_delta = visible_stream.feed(delta)
                                if visible_delta:
                                    content_events.publish("llm.token", {"token": visible_delta})

                                # Check cancellation every 20 tokens to avoid hammering Redis
                                if token_count % 20 == 0 and is_cancelled(job_id):
                                    record_llm_attempt_best_effort(
                                        **attempt_identity,
                                        model=model_name,
                                        feature="resume_optimization",
                                        plan=user_plan,
                                        run_id=job_id,
                                        attempt_number=current_attempt_number,
                                        status="cancelled",
                                        retry_reason="none",
                                        latency_ms=(time.perf_counter() - current_attempt_started) * 1000,
                                        input_tokens=prompt_tokens or None,
                                        output_tokens=completion_tokens or None,
                                    )
                                    content_events.flush()
                                    return _terminal_failure(
                                        {"success": False, "job_id": job_id, "cancelled": True},
                                        {},
                                    )

                        # Gemini's OpenAI-compatible streaming path can spend the
                        # whole token budget on hidden reasoning and emit no visible
                        # content. A non-streaming call for the same request returns
                        # the delimited document reliably, so fall back once per
                        # provider attempt instead of burning the output retry.
                        if not accumulated and _use_platform_base:
                            # This is a second provider request, not a silent
                            # continuation of the first. Record the empty
                            # streaming attempt, then account for the
                            # non-stream call as its own numbered attempt.
                            record_llm_attempt_best_effort(
                                **attempt_identity,
                                model=model_name,
                                feature="resume_optimization",
                                plan=user_plan,
                                run_id=job_id,
                                attempt_number=current_attempt_number,
                                status="error",
                                retry_reason="empty_output",
                                error_class="invalid_response",
                                latency_ms=(time.perf_counter() - current_attempt_started) * 1000,
                                input_tokens=prompt_tokens or None,
                                output_tokens=completion_tokens or None,
                            )
                            provider_call_counter += 1
                            current_attempt_number = provider_call_counter
                            current_attempt_started = time.perf_counter()
                            fallback_kwargs = {
                                key: value
                                for key, value in create_kwargs.items()
                                if key not in {"stream", "stream_options"}
                            }
                            fallback = client.chat.completions.create(
                                **fallback_kwargs, stream=False
                            )
                            fallback_text = (
                                fallback.choices[0].message.content
                                if fallback.choices
                                else ""
                            ) or ""
                            if fallback_text:
                                accumulated = fallback_text
                                token_count = 1
                                usage = getattr(fallback, "usage", None)
                                if usage is not None:
                                    tokens_total += getattr(usage, "total_tokens", 0) or 0
                                    prompt_tokens += getattr(usage, "prompt_tokens", 0) or 0
                                    completion_tokens += getattr(usage, "completion_tokens", 0) or 0
                                visible_delta = visible_stream.feed(fallback_text)
                                if visible_delta:
                                    content_events.publish("llm.token", {"token": visible_delta})
                    provider_failure = None
                    break
                except SoftTimeLimitExceeded:
                    raise
                except Exception as exc:
                    failure = classify_provider_exception(exc)
                    provider_failure = failure
                    logger.warning(
                        "[%s] provider attempt %s/%s failed (%s, status=%s)",
                        job_id,
                        provider_attempt,
                        PROVIDER_MAX_ATTEMPTS,
                        failure.error_class,
                        failure.status_code,
                    )
                    will_retry = (
                        failure.retryable
                        and provider_attempt < PROVIDER_MAX_ATTEMPTS
                        and time.monotonic() < provider_retry_deadline
                        and not is_cancelled(job_id)
                    )
                    record_llm_attempt_best_effort(
                        **attempt_identity,
                        model=model_name,
                        feature="resume_optimization",
                        plan=user_plan,
                        run_id=job_id,
                        attempt_number=current_attempt_number,
                        status="timeout" if failure.error_class == "timeout" else "error",
                        retry_reason=failure.error_class if will_retry else "none",
                        error_class=telemetry_error_class(failure.error_class),
                        latency_ms=(time.perf_counter() - current_attempt_started) * 1000,
                    )
                    if will_retry:
                        delay = retry_delay_seconds(provider_attempt, failure)
                        publish_event(job_id, "job.progress", {
                            "percent": 10,
                            "stage": "llm_optimization",
                            "message": f"Retrying AI provider request in {max(1, round(delay))}s",
                        })
                        time.sleep(delay)
                        continue
                    break

            if provider_failure is not None:
                provider_call_seconds = time.perf_counter() - provider_call_start
                logger.error(
                    "[%s] LLM provider failed terminally (%s)",
                    job_id,
                    provider_failure.error_class,
                )
                record_llm_call(
                    provider, model_name, "error",
                    total_seconds=time.perf_counter() - total_start,
                    prompt_build_seconds=prompt_build_seconds,
                    provider_call_seconds=provider_call_seconds,
                )
                return _terminal_failure(
                    _provider_failure_result(provider_failure),
                    provider_failure.event_fields(stage="llm_optimization", retryable=False),
                )

            if finish_reason == "length":
                record_llm_attempt_best_effort(
                    **attempt_identity,
                    model=model_name,
                    feature="resume_optimization",
                    plan=user_plan,
                    run_id=job_id,
                    attempt_number=current_attempt_number,
                    status="error",
                    retry_reason="truncated" if attempt < MAX_ATTEMPTS else "none",
                    error_class="invalid_response",
                    latency_ms=(time.perf_counter() - current_attempt_started) * 1000,
                    input_tokens=prompt_tokens or None,
                    output_tokens=completion_tokens or None,
                )
                logger.warning(
                    "[%s] attempt %s/%s: LLM output reached the token limit",
                    job_id,
                    attempt,
                    MAX_ATTEMPTS,
                )
                # Ensure the exhausted final attempt cannot pass the delimiter
                # check below merely because a closing marker happened to arrive
                # before a truncated changes payload.
                accumulated = ""
                if attempt < MAX_ATTEMPTS:
                    publish_event(job_id, "job.progress", {
                        "percent": 10,
                        "stage": "llm_optimization",
                        "message": "Retrying — first AI response was truncated",
                    })
                continue

            optimized_latex, raw_changes = parse_delimited_optimization(accumulated, latex_content)
            changes_made = [
                {
                    "section": c.get("section", ""),
                    "change_type": c.get("change_type", "modified"),
                    "reason": c.get("reason", ""),
                }
                for c in raw_changes
            ]

            if "<<<LATEX>>>" in accumulated:
                record_llm_attempt_best_effort(
                    **attempt_identity,
                    model=model_name,
                    feature="resume_optimization",
                    plan=user_plan,
                    run_id=job_id,
                    attempt_number=current_attempt_number,
                    status="success",
                    retry_reason="none",
                    latency_ms=(time.perf_counter() - current_attempt_started) * 1000,
                    input_tokens=prompt_tokens or None,
                    output_tokens=completion_tokens or None,
                )
                break  # got real delimited output — done

            record_llm_attempt_best_effort(
                **attempt_identity,
                model=model_name,
                feature="resume_optimization",
                plan=user_plan,
                run_id=job_id,
                attempt_number=current_attempt_number,
                status="error",
                retry_reason="empty_output" if attempt < MAX_ATTEMPTS else "none",
                error_class="invalid_response",
                latency_ms=(time.perf_counter() - current_attempt_started) * 1000,
                input_tokens=prompt_tokens or None,
                output_tokens=completion_tokens or None,
            )
            logger.warning(
                f"[{job_id}] attempt {attempt}/{MAX_ATTEMPTS}: LLM output missing "
                f"<<<LATEX>>> markers ({len(accumulated)} chars, {token_count} tokens accumulated)"
            )
            if attempt < MAX_ATTEMPTS:
                publish_event(job_id, "job.progress", {
                    "percent": 10,
                    "stage": "llm_optimization",
                    "message": "Retrying — first attempt produced no usable output",
                })

        provider_call_seconds = time.perf_counter() - provider_call_start
        optimization_time = time.time() - start_time

        # Fall back to tiktoken estimate if API didn't return usage
        if tokens_total == 0:
            tokens_total = llm_service.count_tokens(accumulated)

        if "<<<LATEX>>>" not in accumulated:
            # Exhausted every retry with no usable output — this is a real
            # failure, not a resume that "didn't need changes". Say so.
            logger.error(f"[{job_id}] LLM optimization failed after {MAX_ATTEMPTS} attempts — no delimited output")
            result = {
                "success": False,
                "job_id": job_id,
                "error": "The AI didn't return a usable result after retrying. Please try again.",
                "error_code": ERROR_OUTPUT_INVALID,
                "error_class": "invalid_response",
                "retryable": True,
            }
            _terminal_failure(result, {
                "stage": "llm_optimization",
                "error_code": ERROR_OUTPUT_INVALID,
                "error_class": "invalid_response",
                "error_message": "The AI didn't return a usable result after retrying. Please try again.",
                "retryable": True,
            })
            record_llm_call(
                provider, model_name, "error",
                total_seconds=time.perf_counter() - total_start,
                prompt_build_seconds=prompt_build_seconds,
                provider_call_seconds=provider_call_seconds,
            )
            return result

        # Publish llm.complete with parsed LaTeX (not the raw JSON string)
        publish_event(job_id, "llm.complete", {
            "full_content": optimized_latex,
            "tokens_total": tokens_total,
        })

        result = {
            "success": True,
            "job_id": job_id,
            "optimized_latex": optimized_latex,
            "changes_made": changes_made,
            "optimization_time": optimization_time,
            "tokens_used": tokens_total,
        }

        record_llm_call(
            provider,
            model_name,
            "success",
            total_seconds=time.perf_counter() - total_start,
            prompt_build_seconds=prompt_build_seconds,
            provider_call_seconds=provider_call_seconds,
            prompt_tokens=prompt_tokens or None,
            completion_tokens=completion_tokens or None,
            total_tokens=tokens_total or None,
        )

        if not publish_job_result(job_id, result):
            return {"success": False, "job_id": job_id, "error": "Job ownership expired"}
        completion_event = publish_event(job_id, "job.completed", {
            "percent": 100,
            "pdf_job_id": job_id,
            # This is a pure LLM rewrite — no ATS scoring stage runs here, so
            # send None (not a fake 0.0) to avoid a misleading 0/100 "Poor"
            # verdict on the client.
            "ats_score": None,
            "ats_details": None,
            "changes_made": changes_made,
            "compilation_time": 0.0,
            "optimization_time": optimization_time,
            "tokens_used": tokens_total,
        })
        logger.info(
            f"LLM task {task_id} succeeded for job {job_id} ({tokens_total} tokens)"
        )
        if quota_refund and completion_event:
            clear_quota_refund_receipt(job_id)
        return result

    except SoftTimeLimitExceeded:
        elapsed = time.time() - start_time
        record_llm_attempt_best_effort(
            **attempt_identity,
            model=model_name,
            feature="resume_optimization",
            plan=user_plan,
            run_id=job_id,
            attempt_number=current_attempt_number,
            status="timeout",
            retry_reason="none",
            latency_ms=(time.perf_counter() - current_attempt_started) * 1000,
        )
        record_llm_call(provider, model_name, "error", total_seconds=time.perf_counter() - total_start)
        logger.error(f"LLM task {task_id} exceeded soft time limit for job {job_id}", exc_info=True)
        logger.warning(
            "llm_timeout",
            extra={"job_id": job_id, "duration_ms": elapsed * 1000},
            exc_info=True,
        )
        result = {
            "success": False,
            "job_id": job_id,
            "error": "The AI provider timed out. Please try again.",
            "error_code": "llm_timeout",
            "error_class": "timeout",
            "retryable": False,
        }
        _terminal_failure(result, {
            "stage": "llm_optimization",
            "error_code": "llm_timeout",
            "error_class": "timeout",
            "error_message": "The AI provider timed out. Please try again.",
            "retryable": False,
        })
        return result

    except Exception as exc:
        record_llm_call(provider, model_name, "error", total_seconds=time.perf_counter() - total_start)
        logger.error("LLM task %s raised", task_id, extra={"error_type": type(exc).__name__})
        failure = classify_provider_exception(exc)
        record_llm_attempt_best_effort(
            **attempt_identity,
            model=model_name,
            feature="resume_optimization",
            plan=user_plan,
            run_id=job_id,
            attempt_number=current_attempt_number,
            status="timeout" if failure.error_class == "timeout" else "error",
            retry_reason="none",
            error_class=telemetry_error_class(failure.error_class),
            latency_ms=(time.perf_counter() - current_attempt_started) * 1000,
            exc=exc,
        )
        return _terminal_failure(
            _provider_failure_result(failure),
            failure.event_fields(stage="llm_optimization", retryable=False),
        )


# ------------------------------------------------------------------ #
#  Submission helper                                                   #
# ------------------------------------------------------------------ #

def submit_resume_optimization(
    latex_content: str,
    job_description: str,
    job_id: str,
    user_id: Optional[str] = None,
    user_plan: str = "free",
    optimization_level: str = "balanced",
    user_api_key: Optional[str] = None,
    priority: Optional[int] = None,
    metadata: Optional[Dict] = None,
    model: Optional[str] = None,
    quota_refund: Optional[Dict[str, Any]] = None,
) -> str:
    """Enqueue optimize_resume_task on the llm queue."""
    if priority is None:
        priority = get_task_priority(user_plan)

    import os
    if os.environ.get("DEPLOY_TARGET") == "modal":
        from ..core.modal_dispatch import spawn
        spawn("run_llm_task", {
            "latex_content": latex_content,
            "job_description": job_description,
            "job_id": job_id,
            "user_id": user_id,
            "user_plan": user_plan,
            "optimization_level": optimization_level,
            "user_api_key": user_api_key,
            "metadata": metadata,
            "model": model,
            "quota_refund": quota_refund,
        })
        logger.info(f"Modal spawn: LLM optimization for job {job_id}")
        return job_id

    optimize_resume_task.apply_async(
        args=[latex_content, job_description],
        kwargs={
            "job_id": job_id,
            "user_id": user_id,
            "user_plan": user_plan,
            "optimization_level": optimization_level,
            "user_api_key": user_api_key,
            "metadata": metadata,
            "model": model,
            "quota_refund": quota_refund,
        },
        priority=priority,
        queue="llm",
        task_id=job_id,
    )
    logger.info(f"Submitted LLM optimization for job {job_id}")
    return job_id
