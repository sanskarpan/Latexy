"""Typed classification and bounded retry policy for LLM provider failures.

Provider SDKs expose a wide exception hierarchy and some OpenAI-compatible
endpoints return unexpected status codes. Callers must not turn every failure
into a generic ``llm_error``, retry deterministic 4xx responses, or rely on the
SDK's own retry loop while also retrying at the task layer.

This module is the single policy seam:

* deterministic request/auth failures are never retried;
* 429, 408, 5xx, timeouts and connection failures are transient;
* transient retries are bounded and jittered so a busy provider cannot be
  hammered by every worker at the same instant;
* every failure has a stable client-facing ``error_code`` plus the
  allowlisted telemetry ``error_class`` already used by ``llm_call_attempts``.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any, Optional

import openai

# Telemetry-compatible error classes (see llm_call_attempts CHECK constraint).
CLASS_RATE_LIMIT = "rate_limit"
CLASS_TIMEOUT = "timeout"
CLASS_CONNECTION = "connection"
CLASS_PROVIDER = "provider_error"
CLASS_INVALID_REQUEST = "invalid_request"
CLASS_INVALID_RESPONSE = "invalid_response"
CLASS_AUTH = "auth_error"
CLASS_UNKNOWN = "unknown"

# ``llm_call_attempts.error_class`` has a narrower CHECK constraint than the
# additive event vocabulary. Map richer client classes to a compatible
# telemetry class instead of letting the recorder silently drop them.
TELEMETRY_ERROR_CLASSES = frozenset(
    {"timeout", "rate_limit", "connection", "provider_error", "invalid_response", "cancelled", "unknown"}
)

# Stable client-facing error codes. These are additive to the existing
# ``llm_error`` vocabulary and let clients distinguish a retryable outage from
# a rejected request without reading provider diagnostics.
ERROR_RATE_LIMIT = "llm_rate_limit"
ERROR_TIMEOUT = "llm_timeout"
ERROR_CONNECTION = "llm_connection"
ERROR_PROVIDER = "llm_provider_error"
ERROR_INVALID_REQUEST = "llm_invalid_request"
ERROR_AUTH = "llm_auth_error"
ERROR_OUTPUT_INVALID = "llm_output_invalid"
ERROR_UNKNOWN = "llm_error"

# One provider call plus two bounded retries. The output-repair attempt loop is
# separate and intentionally does not multiply this budget without a deadline.
PROVIDER_MAX_ATTEMPTS = 3
PROVIDER_RETRY_BASE_SECONDS = 2.0
PROVIDER_RETRY_MAX_SECONDS = 20.0
# A single provider request is bounded at 60s; this budget permits one
# timeout retry while staying below the worker's 150s soft limit.
PROVIDER_RETRY_BUDGET_SECONDS = 90.0


@dataclass(frozen=True)
class ProviderFailure:
    """A non-secret, typed description of one provider failure."""

    error_class: str
    error_code: str
    message: str
    retryable: bool
    status_code: Optional[int] = None
    retry_after_seconds: Optional[float] = None

    def event_fields(self, *, stage: str, retryable: bool = False) -> dict[str, Any]:
        """Return bounded job-event fields. Raw provider bodies never enter this."""
        payload: dict[str, Any] = {
            "stage": stage,
            "error_code": self.error_code,
            "error_class": self.error_class,
            "error_message": self.message,
            "retryable": retryable,
        }
        if self.status_code is not None:
            payload["provider_status"] = self.status_code
        return payload

    def result_fields(self) -> dict[str, Any]:
        """Return additive typed fields persisted with a failed job result."""
        return {
            "error": self.message,
            "error_code": self.error_code,
            "error_class": self.error_class,
            "retryable": self.retryable,
        }


def _status_code(exc: BaseException) -> Optional[int]:
    value = getattr(exc, "status_code", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _retry_after_seconds(exc: BaseException) -> Optional[float]:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("retry-after")
    except Exception:
        return None
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        # HTTP-date Retry-After values are provider-controlled; ignore rather
        # than parse arbitrary date strings under a tight worker deadline.
        return None
    if value < 0:
        return None
    return value


def _failure(
    *,
    error_class: str,
    error_code: str,
    message: str,
    retryable: bool,
    exc: Optional[BaseException] = None,
) -> ProviderFailure:
    return ProviderFailure(
        error_class=error_class,
        error_code=error_code,
        message=message,
        retryable=retryable,
        status_code=_status_code(exc) if exc is not None else None,
        retry_after_seconds=_retry_after_seconds(exc) if exc is not None else None,
    )


def _message_for(error_class: str) -> str:
    return {
        CLASS_RATE_LIMIT: "The AI provider is temporarily rate limiting requests. Please try again shortly.",
        CLASS_TIMEOUT: "The AI provider did not respond in time. Please try again.",
        CLASS_CONNECTION: "The AI provider could not be reached. Please try again.",
        CLASS_PROVIDER: "The AI provider is temporarily unavailable. Please try again shortly.",
        CLASS_INVALID_REQUEST: "The AI provider rejected this optimization request.",
        CLASS_INVALID_RESPONSE: "The AI provider returned an unusable optimization result. Please try again.",
        CLASS_AUTH: "The AI provider rejected the configured credentials.",
        CLASS_UNKNOWN: "The AI provider request failed.",
    }.get(error_class, "The AI provider request failed.")


def output_invalid_failure(message: Optional[str] = None) -> ProviderFailure:
    """Return the typed failure for a provider response that cannot be used.

    A missing delimiter, empty document or malformed envelope is an output
    problem, not a deterministic request rejection and not a transient outage.
    It never carries a provider body, only the stable failure contract.
    """
    return ProviderFailure(
        error_class=CLASS_INVALID_RESPONSE,
        error_code=ERROR_OUTPUT_INVALID,
        message=message or _message_for(CLASS_INVALID_RESPONSE),
        retryable=True,
    )


def classify_provider_exception(exc: BaseException) -> ProviderFailure:
    """Map a provider/SDK exception to a typed, allowlisted failure.

    Retryability is deliberately narrow: only 408/429/5xx, timeouts and
    connection failures. Deterministic 4xx responses, auth failures and
    malformed local responses fail immediately with their own error code.
    """
    status = _status_code(exc)

    if isinstance(exc, openai.APITimeoutError) or isinstance(exc, TimeoutError):
        return _failure(
            error_class=CLASS_TIMEOUT,
            error_code=ERROR_TIMEOUT,
            message=_message_for(CLASS_TIMEOUT),
            retryable=True,
            exc=exc,
        )

    if isinstance(exc, openai.RateLimitError) or status == 429:
        return _failure(
            error_class=CLASS_RATE_LIMIT,
            error_code=ERROR_RATE_LIMIT,
            message=_message_for(CLASS_RATE_LIMIT),
            retryable=True,
            exc=exc,
        )

    if isinstance(exc, openai.APIConnectionError):
        return _failure(
            error_class=CLASS_CONNECTION,
            error_code=ERROR_CONNECTION,
            message=_message_for(CLASS_CONNECTION),
            retryable=True,
            exc=exc,
        )

    if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)) or status in {401, 403}:
        return _failure(
            error_class=CLASS_AUTH,
            error_code=ERROR_AUTH,
            message=_message_for(CLASS_AUTH),
            retryable=False,
            exc=exc,
        )

    if status is not None:
        if status == 408:
            return _failure(
                error_class=CLASS_TIMEOUT,
                error_code=ERROR_TIMEOUT,
                message=_message_for(CLASS_TIMEOUT),
                retryable=True,
                exc=exc,
            )
        if 400 <= status < 500:
            return _failure(
                error_class=CLASS_INVALID_REQUEST,
                error_code=ERROR_INVALID_REQUEST,
                message=_message_for(CLASS_INVALID_REQUEST),
                retryable=False,
                exc=exc,
            )
        if status >= 500:
            return _failure(
                error_class=CLASS_PROVIDER,
                error_code=ERROR_PROVIDER,
                message=_message_for(CLASS_PROVIDER),
                retryable=True,
                exc=exc,
            )

    if isinstance(exc, openai.OpenAIError):
        # Unknown SDK failures are not safe to replay: they may represent a
        # deterministic request rejection that did not expose a status code.
        return _failure(
            error_class=CLASS_PROVIDER,
            error_code=ERROR_PROVIDER,
            message=_message_for(CLASS_PROVIDER),
            retryable=False,
            exc=exc,
        )

    # Compatibility for narrowed test doubles and non-SDK transport errors.
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if "timeout" in name or "timed out" in text or "timeout" in text:
        return _failure(
            error_class=CLASS_TIMEOUT,
            error_code=ERROR_TIMEOUT,
            message=_message_for(CLASS_TIMEOUT),
            retryable=True,
            exc=exc,
        )
    if "ratelimit" in name or "rate limit" in text or "too many requests" in text:
        return _failure(
            error_class=CLASS_RATE_LIMIT,
            error_code=ERROR_RATE_LIMIT,
            message=_message_for(CLASS_RATE_LIMIT),
            retryable=True,
            exc=exc,
        )
    if any(marker in name for marker in ("connection", "connect", "network", "transport")):
        return _failure(
            error_class=CLASS_CONNECTION,
            error_code=ERROR_CONNECTION,
            message=_message_for(CLASS_CONNECTION),
            retryable=True,
            exc=exc,
        )

    return _failure(
        error_class=CLASS_UNKNOWN,
        error_code=ERROR_UNKNOWN,
        message=_message_for(CLASS_UNKNOWN),
        retryable=False,
        exc=exc,
    )


def telemetry_error_class(error_class: str) -> str:
    """Return a value accepted by the LLM attempt telemetry constraint."""
    return error_class if error_class in TELEMETRY_ERROR_CLASSES else CLASS_PROVIDER


def retry_delay_seconds(
    attempt_number: int,
    failure: ProviderFailure,
    *,
    rng: Any = random,
) -> float:
    """Return a bounded, jittered delay for a failed transient attempt.

    ``attempt_number`` is 1-based. Equal jitter keeps half the exponential
    delay deterministic and spreads the other half uniformly, with both the
    provider's Retry-After hint and the final delay capped.
    """
    attempt = max(1, int(attempt_number))
    if failure.retry_after_seconds is not None:
        base = failure.retry_after_seconds
    else:
        base = PROVIDER_RETRY_BASE_SECONDS * (2 ** (attempt - 1))
    base = min(max(base, 0.0), PROVIDER_RETRY_MAX_SECONDS)
    half = base / 2
    return round(half + rng.uniform(0, half), 3)
