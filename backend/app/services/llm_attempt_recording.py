"""Privacy-safe recording helpers for per-attempt LLM latency telemetry.

Call sites pass bounded identifiers and an optional exception; this module
normalizes both into the small allowlisted vocabularies enforced by the
``llm_call_attempts`` table. Raw exception messages, prompts, documents, user
identifiers and API keys are never persisted.

``record_llm_attempt`` is the async, transaction-joining entry point used by
tests and request-scoped code. ``record_llm_attempt_best_effort`` is the
fire-and-forget bridge for synchronous Celery workers;
``record_llm_attempt_async_best_effort`` is the awaited equivalent for async
request-scoped callers (for example BYOK generate routes) that already run
inside an event loop. Telemetry must never change a job's terminal outcome, so
every persistence failure is swallowed and logged without payload details.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
from typing import Any
from urllib.parse import urlparse

from ..core.config import PLAN_FAMILY_ALIASES
from ..core.logging import get_logger
from ..database import models
from .prompt_registry import (
    UNKNOWN_PROMPT_ID,
    UNKNOWN_PROMPT_VERSION,
    normalize_prompt_id,
    normalize_prompt_version,
)

logger = get_logger(__name__)

STATUSES = frozenset({"success", "error", "timeout", "cancelled"})
RETRY_REASONS = frozenset(
    {
        "none",
        "timeout",
        "rate_limit",
        "connection",
        "provider_error",
        "empty_output",
        "truncated",
        "invalid_response",
        "cancelled",
        "unknown",
    }
)
ERROR_CLASSES = frozenset(
    {
        "timeout",
        "rate_limit",
        "connection",
        "provider_error",
        "invalid_response",
        "cancelled",
        "unknown",
    }
)
FALLBACK_REASONS = frozenset(
    {
        "none",
        "timeout",
        "rate_limit",
        "connection",
        "provider_error",
        "invalid_response",
        "cancelled",
        "unknown",
        "model_override",
    }
)

_DEFAULT = "unknown"
_MAX_PROVIDER = 64
_MAX_MODEL = 160
_MAX_FEATURE = 120
_MAX_PLAN = 50
_MAX_COST_USD = 999999.999999
_KNOWN_PROVIDER_TYPES = (
    "openai_compatible",
    "openrouter",
    "anthropic",
    "openai",
    "gemini",
)
_UUID_SUFFIX_RE = re.compile(r"_[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$")
# Dated/versioned provider snapshots are aliases of the same model family.
# Examples: gpt-4o-mini-2024-07-18, claude-sonnet-4-20250514, gpt-4-0613,
# gemini-2.0-flash-001, model@20240620. Only a different model family is a
# routing override, never a provider's dated snapshot response.
_MODEL_SNAPSHOT_SUFFIX_RE = re.compile(
    r"(?:(?:-|@)(?:20\d{2}-\d{2}-\d{2}|\d{8}|\d{4}|\d{3})|-(?:v\d+|preview|latest))$"
)


def _text(value: Any, limit: int, default: str = _DEFAULT) -> str:
    if not isinstance(value, str):
        return default
    normalized = value.strip().lower()
    if not normalized:
        return default
    return normalized[:limit]


def _finite_ms(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return round(number, 3)


def normalize_provider_key(value: Any) -> str:
    """Collapse a stored provider key (``openai_<user_id>``) to its type.

    Telemetry must never persist the user-id-bearing per-key name used by the
    BYOK provider registry. Known provider families are reduced to their type
    and any trailing UUID-like tenant suffix is stripped from other labels.
    """
    normalized = _text(value, 256, "unknown")
    if normalized == "unknown":
        return normalized
    for provider_type in _KNOWN_PROVIDER_TYPES:
        if normalized == provider_type or normalized.startswith(provider_type + "_"):
            return provider_type
    without_suffix = _UUID_SUFFIX_RE.sub("", normalized)
    return (without_suffix or "unknown")[:_MAX_PROVIDER]


def _optional_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    return normalized[:limit]


def _optional_provider(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    return normalize_provider_key(value)


def _token_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def _cost_usd(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0 or number > _MAX_COST_USD:
        return None
    return round(number, 6)




def provider_type_for_base_url(base_url: Any, *, default: str = "openai") -> str:
    """Return the provider TYPE implied by an explicit OpenAI-compatible URL."""
    if not isinstance(base_url, str) or not base_url.strip():
        return normalize_provider_key(default)
    host = (urlparse(base_url.strip()).hostname or "").lower()
    if host == "api.openai.com":
        return "openai"
    if host == "generativelanguage.googleapis.com":
        return "gemini"
    if host == "openrouter.ai":
        return "openrouter"
    if not host:
        return normalize_provider_key(default)
    return "openai_compatible"


def normalize_model_family(value: Any) -> str:
    """Collapse a model identifier to its material family.

    Provider namespace prefixes (``openai/gpt-4o-mini``) and dated/versioned
    snapshot suffixes (``-2024-07-18``, ``-20250514``, ``-0613``, ``-001``)
    do not change the model family. A genuinely different family still does.
    """
    if not isinstance(value, str):
        return ""
    normalized = value.strip().lower().rsplit("/", 1)[-1]
    if not normalized:
        return ""
    while True:
        stripped = _MODEL_SNAPSHOT_SUFFIX_RE.sub("", normalized)
        if stripped == normalized or not stripped:
            return normalized
        normalized = stripped


def models_match(left: Any, right: Any) -> bool:
    """Return True when two model names refer to the same material family."""
    left_family = normalize_model_family(left)
    right_family = normalize_model_family(right)
    return left_family == right_family


def response_token_usage(response: Any) -> tuple[int | None, int | None]:
    """Extract safe integer prompt/completion token counts from a response."""
    usage = getattr(response, "usage", None)
    if usage is None and isinstance(response, dict):
        usage = response.get("usage")

    def _count(name: str) -> int | None:
        if usage is None:
            return None
        value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    return _count("prompt_tokens"), _count("completion_tokens")

def run_reference(run_id: Any) -> str | None:
    """Return a stable opaque reference, never the original job/user id."""
    if run_id is None:
        return None
    candidate = str(run_id).strip()
    if not candidate:
        return None
    return hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:32]


def classify_exception(
    exc: BaseException | None,
    *,
    status: str | None = None,
) -> tuple[str, str | None, str]:
    """Map an exception to (status, error_class, retry_reason) allowlists.

    Only the exception type name and a few generic substrings are inspected;
    the message itself never leaves this function.
    """
    if status in STATUSES and exc is None:
        return status, None, "none"
    if exc is None:
        return (status if status in STATUSES else "error"), None, "none"

    name = type(exc).__name__.lower()
    message = str(exc).lower()
    if status == "cancelled" or "cancel" in name:
        return "cancelled", "cancelled", "cancelled"
    if (
        "softtimelimit" in name
        or "timeout" in name
        or "timed out" in message
        or "deadline" in message
    ):
        return "timeout", "timeout", "timeout"
    if "ratelimit" in name or "rate limit" in message or "too many requests" in message:
        return "error", "rate_limit", "rate_limit"
    if any(
        marker in name
        for marker in ("connection", "connect", "network", "transport")
    ):
        return "error", "connection", "connection"
    if any(
        marker in name
        for marker in ("jsondecode", "validation", "parse", "valueerror")
    ):
        return "error", "invalid_response", "invalid_response"
    return "error", "provider_error", "provider_error"


def _retry_reason(value: Any) -> str:
    normalized = _text(value, 64, "none")
    return normalized if normalized in RETRY_REASONS else "none"


def _fallback_reason(value: Any) -> str:
    normalized = _text(value, 64, "none")
    return normalized if normalized in FALLBACK_REASONS else "none"


def classify_fallback_reason(
    exc: BaseException | None,
    *,
    status: str | None = None,
) -> str:
    """Map a failure to the allowlisted ``fallback_reason`` vocabulary."""
    if exc is None:
        return "none"
    _, error_class, retry_reason = classify_exception(exc, status=status)
    for candidate in (retry_reason, error_class):
        if candidate in FALLBACK_REASONS and candidate != "none":
            return candidate
    return "unknown"


def _error_class(value: Any) -> str | None:
    if value is None:
        return None
    normalized = _text(value, 64, "unknown")
    return normalized if normalized in ERROR_CLASSES else "unknown"


def _plan(value: Any) -> str:
    normalized = _text(value, _MAX_PLAN, _DEFAULT)
    if normalized == _DEFAULT:
        return normalized
    return PLAN_FAMILY_ALIASES.get(normalized, normalized)


def build_attempt(
    *,
    provider: Any,
    model: Any,
    feature: Any,
    plan: Any,
    run_id: Any = None,
    run_ref: Any = None,
    attempt_number: Any = 1,
    status: Any = "success",
    retry_reason: Any = None,
    error_class: Any = None,
    latency_ms: Any = None,
    exc: BaseException | None = None,
    requested_provider: Any = None,
    requested_model: Any = None,
    fallback_reason: Any = None,
    prompt_id: Any = None,
    prompt_version: Any = None,
    input_tokens: Any = None,
    output_tokens: Any = None,
    cost_usd: Any = None,
) -> dict[str, Any]:
    """Normalize arbitrary caller input into a safe row payload."""
    normalized_status, inferred_class, inferred_reason = classify_exception(
        exc, status=str(status) if status is not None else None
    )
    if normalized_status == "success":
        reason = "none"
    elif retry_reason is not None:
        reason = _retry_reason(retry_reason)
    else:
        reason = inferred_reason

    provider_value = normalize_provider_key(provider)
    model_value = _text(model, _MAX_MODEL, "unknown")
    requested_provider_value = _optional_provider(requested_provider)
    requested_model_value = _optional_text(requested_model, _MAX_MODEL)
    fallback_value = _fallback_reason(fallback_reason)

    # A caller that routed to a different provider/model must never be able to
    # log the downgrade as a silent "none" fallback. Preserve an explicit
    # allowlisted reason; otherwise classify it conservatively as unknown.
    mismatch = (
        requested_provider_value is not None
        and requested_provider_value != provider_value
    ) or (
        requested_model_value is not None
        and not models_match(requested_model_value, model_value)
    )
    if mismatch and fallback_value == "none":
        fallback_value = "unknown"

    return {
        "provider": provider_value,
        "model": model_value,
        "feature": _text(feature, _MAX_FEATURE, "unknown"),
        "plan": _plan(plan),
        "run_ref": run_reference(run_ref if run_ref is not None else run_id),
        "attempt_number": max(1, int(attempt_number)) if isinstance(attempt_number, int) else 1,
        "status": normalized_status,
        "retry_reason": reason,
        "error_class": _error_class(error_class) if error_class is not None else inferred_class,
        "latency_ms": _finite_ms(latency_ms),
        "requested_provider": requested_provider_value,
        "requested_model": requested_model_value,
        "fallback_reason": fallback_value,
        "prompt_id": normalize_prompt_id(prompt_id) if prompt_id is not None else UNKNOWN_PROMPT_ID,
        "prompt_version": (
            normalize_prompt_version(prompt_version)
            if prompt_version is not None
            else UNKNOWN_PROMPT_VERSION
        ),
        "input_tokens": _token_count(input_tokens),
        "output_tokens": _token_count(output_tokens),
        "cost_usd": _cost_usd(cost_usd),
    }


async def record_llm_attempt(db: Any, **kwargs: Any) -> models.LLMCallAttempt:
    """Add one attempt row to the caller's transaction."""
    payload = build_attempt(**kwargs)
    row = models.LLMCallAttempt(**payload)
    db.add(row)
    await db.flush()
    return row


async def _write_best_effort(payload: dict[str, Any]) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from ..utils.db_url import resolve_database_url

    database_url = resolve_database_url()
    if not database_url:
        return
    engine = create_async_engine(database_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            session.add(models.LLMCallAttempt(**payload))
            await session.commit()
    finally:
        await engine.dispose()


async def record_llm_attempt_async_best_effort(**kwargs: Any) -> None:
    """Await persistence from an async route/worker without ever failing it.

    Safe to call while an event loop is already running (unlike the sync
    bridge, which deliberately skips in that case). Failure to write telemetry
    is swallowed and logged by exception class only.
    """
    try:
        payload = build_attempt(**kwargs)
        await _write_best_effort(payload)
    except Exception as exc:
        logger.warning(
            "llm_attempt_record_failed",
            extra={"error_type": type(exc).__name__},
        )


def record_llm_attempt_best_effort(**kwargs: Any) -> None:
    """Persist an attempt from a synchronous worker without ever failing it.

    Sync helpers are also invoked from async request handlers. When a loop is
    already running, dispatch the write on a short-lived daemon thread instead
    of silently dropping the attempt.
    """
    try:
        payload = build_attempt(**kwargs)
    except Exception as exc:
        logger.warning(
            "llm_attempt_record_failed",
            extra={"error_type": type(exc).__name__},
        )
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            asyncio.run(_write_best_effort(payload))
        except Exception as exc:
            logger.warning(
                "llm_attempt_record_failed",
                extra={"error_type": type(exc).__name__},
            )
        return

    def _run_write() -> None:
        try:
            asyncio.run(_write_best_effort(payload))
        except Exception as exc:
            logger.warning(
                "llm_attempt_record_failed",
                extra={"error_type": type(exc).__name__},
            )

    try:
        import threading

        threading.Thread(
            target=_run_write,
            name="llm-attempt-record",
            daemon=True,
        ).start()
    except Exception as exc:
        logger.warning(
            "llm_attempt_record_failed",
            extra={"error_type": type(exc).__name__},
        )
