"""Typed provider-failure classification and bounded retry policy (#2296)."""

from types import SimpleNamespace

import httpx
import openai

from app.services.llm_error_taxonomy import (
    ERROR_AUTH,
    ERROR_CONNECTION,
    ERROR_INVALID_REQUEST,
    ERROR_PROVIDER,
    ERROR_RATE_LIMIT,
    ERROR_TIMEOUT,
    ERROR_UNKNOWN,
    PROVIDER_RETRY_MAX_SECONDS,
    classify_provider_exception,
    retry_delay_seconds,
)

REQUEST = httpx.Request("POST", "https://provider.example.test/v1/chat/completions")


def _response(status: int, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, request=REQUEST, headers=headers or {})


def _status_error(cls, status: int, headers: dict | None = None):
    return cls("synthetic provider failure", response=_response(status, headers), body=None)


def test_rate_limit_is_transient_rate_limit():
    failure = classify_provider_exception(_status_error(openai.RateLimitError, 429))
    assert failure.error_code == ERROR_RATE_LIMIT
    assert failure.error_class == "rate_limit"
    assert failure.retryable is True
    assert failure.status_code == 429


def test_server_error_is_transient_provider_error():
    failure = classify_provider_exception(_status_error(openai.InternalServerError, 503))
    assert failure.error_code == ERROR_PROVIDER
    assert failure.error_class == "provider_error"
    assert failure.retryable is True


def test_timeout_is_transient_timeout():
    failure = classify_provider_exception(openai.APITimeoutError(request=REQUEST))
    assert failure.error_code == ERROR_TIMEOUT
    assert failure.error_class == "timeout"
    assert failure.retryable is True


def test_connection_failure_is_transient_connection():
    failure = classify_provider_exception(openai.APIConnectionError(request=REQUEST))
    assert failure.error_code == ERROR_CONNECTION
    assert failure.error_class == "connection"
    assert failure.retryable is True


def test_bad_request_is_deterministic_and_not_retried():
    failure = classify_provider_exception(_status_error(openai.BadRequestError, 400))
    assert failure.error_code == ERROR_INVALID_REQUEST
    assert failure.error_class == "invalid_request"
    assert failure.retryable is False


def test_not_found_is_deterministic_and_not_retried():
    failure = classify_provider_exception(_status_error(openai.NotFoundError, 404))
    assert failure.error_code == ERROR_INVALID_REQUEST
    assert failure.retryable is False


def test_authentication_failure_is_not_retried():
    failure = classify_provider_exception(_status_error(openai.AuthenticationError, 401))
    assert failure.error_code == ERROR_AUTH
    assert failure.error_class == "auth_error"
    assert failure.retryable is False


def test_unclassified_transport_error_is_not_replayed():
    failure = classify_provider_exception(RuntimeError("synthetic unexpected failure"))
    assert failure.error_code == ERROR_UNKNOWN
    assert failure.error_class == "unknown"
    assert failure.retryable is False


def test_retry_after_is_used_as_the_bounded_base_delay():
    failure = classify_provider_exception(
        _status_error(openai.RateLimitError, 429, headers={"retry-after": "8"})
    )
    assert failure.retry_after_seconds == 8

    class FixedRng:
        def uniform(self, low, high):
            assert low == 0
            assert high == 4
            return 4

    assert retry_delay_seconds(1, failure, rng=FixedRng()) == 8


def test_retry_after_is_capped_and_jitter_stays_within_bounds():
    failure = classify_provider_exception(
        _status_error(openai.RateLimitError, 429, headers={"retry-after": "3600"})
    )

    class MaxRng:
        def uniform(self, low, high):
            assert high <= PROVIDER_RETRY_MAX_SECONDS
            assert 0 <= low <= high
            return high

    delay = retry_delay_seconds(1, failure, rng=MaxRng())
    assert delay == PROVIDER_RETRY_MAX_SECONDS


def test_exponential_backoff_grows_and_never_exceeds_the_cap():
    failure = classify_provider_exception(_status_error(openai.InternalServerError, 503))
    rng = SimpleNamespace(uniform=lambda low, high: high)
    first = retry_delay_seconds(1, failure, rng=rng)
    second = retry_delay_seconds(2, failure, rng=rng)
    far = retry_delay_seconds(20, failure, rng=rng)
    assert first < second
    assert second == 4
    assert far == PROVIDER_RETRY_MAX_SECONDS
