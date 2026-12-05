"""
Modal task dispatcher — used when DEPLOY_TARGET=modal.

Call spawn(function_name, payload) to fire-and-forget a Modal function.
All imports are lazy so this module is safe to import in local-dev mode.
"""
import asyncio
import logging
import weakref
from collections.abc import Callable
from typing import Any

from .engine_observability import engine_span
from .tracing import inject_trace_context

logger = logging.getLogger(__name__)

_APP_NAME = "latexy-backend"
_SUBMISSION_CONCURRENCY = 8
_submission_limits: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _require_active_authority() -> None:
    # Resolve lazily to keep this dispatcher import-safe in local/test modes.
    from .redis_authority import require_active_authority_sync

    require_active_authority_sync()


async def submit_async(submission: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run an existing broker submission without blocking the API event loop.

    The semaphore bounds SDK calls admitted to the executor. Shielding the
    runner is deliberate: cancelling the HTTP request cannot stop a spawn
    already running in a thread, and must not free its permit prematurely.
    Callers retain their durable dispatch intent before awaiting this helper.
    Both Modal and Celery keep their existing synchronous payload builders.
    """
    # Check before creating a permit or scheduling any broker/provider call.
    # The check itself performs a bounded read in a worker thread.
    with engine_span("modal_authority"):
        await asyncio.to_thread(_require_active_authority)
    loop = asyncio.get_running_loop()
    limit = _submission_limits.setdefault(loop, asyncio.Semaphore(_SUBMISSION_CONCURRENCY))
    with engine_span("dispatch_wait"):
        await limit.acquire()

    async def run() -> Any:
        try:
            def execute() -> Any:
                # The difference between dispatch_call and dispatch_submit is
                # the default-executor queue delay; sub-spans inside the
                # submission cover the SDK/payload work.
                with engine_span("dispatch_submit"):
                    return submission(*args, **kwargs)

            with engine_span("dispatch_call"):
                return await asyncio.to_thread(execute)
        finally:
            limit.release()

    runner = asyncio.create_task(run())

    def observe(task: asyncio.Task) -> None:
        # Retrieve errors even if a disconnected caller no longer awaits us.
        # Its durable dispatch intent remains available to recovery workers.
        if not task.cancelled():
            task.exception()

    runner.add_done_callback(observe)
    return await asyncio.shield(runner)


def spawn(function_name: str, payload: dict) -> None:
    """Fire-and-forget a Modal function by name."""
    with engine_span("modal_authority"):
        _require_active_authority()
    import modal  # noqa: PLC0415 — intentionally lazy
    with engine_span("modal_hydrate"):
        fn = modal.Function.from_name(_APP_NAME, function_name)
    if function_name in {"run_latex_task", "run_orchestrator_task", "run_llm_task"}:
        carrier = inject_trace_context({})
        safe_carrier = {key: value for key, value in carrier.items() if key in {"traceparent", "tracestate"}}
        if safe_carrier:
            payload = {**payload, "_trace_context": safe_carrier}
    with engine_span("modal_spawn"):
        call = fn.spawn(payload)
    # Record the accepted spawn before the request returns. The worker removes
    # it on start; recovery can then cancel the abandoned Modal call instead of
    # issuing a Celery revoke that has no consumer in production.
    try:
        from .modal_job_state import record_spawn

        job_id = payload.get("job_id") if isinstance(payload, dict) else None
        if isinstance(job_id, str) and job_id:
            with engine_span("modal_record_spawn"):
                record_spawn(job_id, function_name, getattr(call, "object_id", None))
    except Exception:  # noqa: BLE001 - telemetry must never fail a spawn
        logger.debug("Modal spawn telemetry unavailable", exc_info=True)
    logger.debug("Modal spawn: %s", function_name)
