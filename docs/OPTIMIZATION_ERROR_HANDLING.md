# Resume optimization failure policy (#2296)

This document records the locally verifiable contract for provider failures on
the paid resume-optimization paths and the production-only evidence that still
has to be collected before the audit issue can close.

## Paths covered

| Path | Code | Policy owner |
| --- | --- | --- |
| `POST /optimize`, `POST /optimize-and-compile` | `app/services/llm_service.py` | synchronous retry loop + typed response |
| `/jobs/submit` (`llm_optimization`) and `/api/v1/optimize` | `app/workers/llm_worker.py` | bounded worker retry loop + one fenced terminal event |
| Quota compensation | `app/services/entitlement_service.py`, `app/workers/quota_refund.py` | receipt-scoped / job-scoped single refund marker |

## Classification

`app/services/llm_error_taxonomy.py` is the single policy seam. It maps SDK and
OpenAI-compatible exceptions to one bounded `error_class` and a stable
client-facing `error_code`:

| Condition | `error_class` | `error_code` | Retried |
| --- | --- | --- | --- |
| HTTP 408, `APITimeoutError`, `TimeoutError` | `timeout` | `llm_timeout` | yes |
| HTTP 429, `RateLimitError` | `rate_limit` | `llm_rate_limit` | yes |
| HTTP 5xx | `provider_error` | `llm_provider_error` | yes |
| Connection/network failure | `connection` | `llm_connection` | yes |
| HTTP 400/404/422 and other deterministic 4xx | `invalid_request` | `llm_invalid_request` | no |
| HTTP 401/403, `AuthenticationError`, `PermissionDeniedError` | `auth_error` | `llm_auth_error` | no |
| Missing/unusable output (empty text, no `<<<LATEX>>>`, empty document) | `invalid_response` | `llm_output_invalid` | no retry inside the call; the client may retry |
| Unclassified local failure | `unknown` | `llm_error` | no |

Raw provider bodies and messages are never returned to users or persisted in job
events. Only the class, code, allowlisted provider status and a bounded message
are recorded.

## Bounded retry

- `PROVIDER_MAX_ATTEMPTS = 3` (one initial call plus two retries).
- Delays use equal jitter with exponential growth capped at
  `PROVIDER_RETRY_MAX_SECONDS = 20`, and honor a numeric `Retry-After` hint.
- `PROVIDER_RETRY_BUDGET_SECONDS = 90` bounds the whole retry loop so the
  worker stays below its 150-second soft limit.
- The OpenAI SDK is always constructed with `max_retries=0`; the explicit loop
  is the only retry authority.
- Deterministic 4xx/auth failures make exactly one provider call.
- The worker emits one fenced `job.failed`/`job.cancelled` (or one
  `job.completed`) per job. A duplicate delivery that loses admission publishes
  nothing and refunds nothing.

## Quota compensation

- Synchronous `/optimize` consumes one `optimizations` unit only after request
  validation. A typed `success=false`, or an unexpected exception, calls
  `refund_quota` once; the `QuotaTicket.receipt_id` makes a second handler a
  no-op.
- Worker jobs serialize the quota receipt and refund through the atomic
  `latexy:quota-refund:<dimension>:<job_id>` marker, so Celery redelivery or a
  late cancellation cannot refund twice.
- A successful job clears the pending receipt only after the terminal
  completion event is accepted.

## Regression tests

- `backend/test/test_llm_error_taxonomy.py` — classification, Retry-After and
  jitter bounds.
- `backend/test/test_llm_service_provider_errors.py` — direct-path success,
  missing usage, empty/undelimited output, 4xx no-retry, 429/5xx retry.
- `backend/test/test_optimize_direct_refund.py` — `/optimize` success charges
  once, typed failure refunds once, unexpected 500 refunds once.
- `backend/test/test_llm_worker.py` — worker success, deterministic failure,
  transient retry, exhausted retries, duplicate delivery, refund-once and
  exactly-one terminal event.

All provider responses in these tests are synthetic; no paid call is made.

## Production-only gap

The remaining acceptance criterion is a live canary:
`POST /optimize` must complete with a real artifact on the production platform
key and provider account, and the live event stream must show the provider
status/finish reason when it does not. That requires the production secret
(platform key or provider base URL) and the provider console, neither of which
is available in this worktree. The local tests prove the policy and money
contract, but they cannot prove the production provider currently returns
delimited output.
