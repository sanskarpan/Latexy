"""Bounded Idempotency-Key support for job submission.

A repeated logical submit (double-click, gateway retry, offline replay) must
return the original job id without charging quota or dispatching a second
worker. The claim is stored in Redis and keyed by an opaque hash of the caller
scope plus the caller's header value. Only the job id, a request-body hash and
the already-public submission response fields are stored; source text, provider
payloads and credentials never enter this key.

Failures before a dispatch intent release the claim so a genuine retry can
proceed. Ambiguous or accepted dispatch keeps it, which is what prevents a
retry from creating a second billable job.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

from ..core.config import settings
from ..core.logging import get_logger

logger = get_logger(__name__)

IDEMPOTENCY_HEADER = "Idempotency-Key"
KEY_PREFIX = "latexy:job:idempotency:"
_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_CLAIM_SCRIPT = """
local result = redis.call('SET', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2])
if result then
  return {1, ARGV[1]}
end
return {0, redis.call('GET', KEYS[1]) or ''}
"""

_COMPLETE_SCRIPT = """
local existing = redis.call('GET', KEYS[1])
if not existing then return 0 end
local ok, parsed = pcall(cjson.decode, existing)
if not ok or type(parsed) ~= 'table' or parsed['job_id'] ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
return 1
"""

_RELEASE_SCRIPT = """
local existing = redis.call('GET', KEYS[1])
if not existing then return 0 end
local ok, parsed = pcall(cjson.decode, existing)
if not ok or type(parsed) ~= 'table' or parsed['job_id'] ~= ARGV[1] then return 0 end
return redis.call('DEL', KEYS[1])
"""


@dataclass(frozen=True)
class IdempotencyClaim:
    outcome: str  # claimed|replay|conflict|disabled|unavailable
    job_id: str | None = None
    estimated_time: int | None = None
    message: str | None = None


def normalize_idempotency_key(value: str | None) -> str | None:
    """Return a validated header value, or ``None`` when the caller omitted it.

    Raises ``ValueError`` for a supplied but unsafe/oversized key so the route
    can answer with a typed 422 instead of silently disabling protection.
    """
    if value is None:
        return None
    candidate = value.strip()
    if not candidate:
        return None
    if not _KEY_RE.fullmatch(candidate):
        raise ValueError("Idempotency-Key must be 1-128 characters of letters, digits, dot, colon, underscore or hyphen")
    return candidate


def caller_scope(
    *,
    user_id: str | None,
    device_fingerprint: str | None,
    ip_address: str | None,
) -> str | None:
    """Bind a key to one caller so another caller cannot replay it."""
    if user_id:
        return f"user:{user_id}"
    if device_fingerprint:
        return f"device:{device_fingerprint}"
    if ip_address:
        return f"ip:{ip_address}"
    return None


def request_fingerprint(payload: Mapping[str, Any]) -> str:
    """Hash the request fields that define one logical job submission."""
    serialized = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _redis_key(scope: str, key: str) -> str:
    digest = hashlib.sha256(f"{scope}\0{key}".encode("utf-8")).hexdigest()
    return KEY_PREFIX + digest


def _claim_value(job_id: str, fingerprint: str) -> str:
    return json.dumps(
        {"job_id": job_id, "body_sha256": fingerprint, "state": "in_progress"},
        sort_keys=True, separators=(",", ":"),
    )


def _completed_value(
    *,
    job_id: str,
    fingerprint: str,
    estimated_time: int | None,
    message: str,
) -> str:
    return json.dumps(
        {
            "job_id": job_id,
            "body_sha256": fingerprint,
            "state": "accepted",
            "estimated_time": estimated_time,
            "message": message,
        },
        sort_keys=True, separators=(",", ":"),
    )


def _parse_existing(raw: Any, fingerprint: str) -> tuple[str, dict[str, Any]] | None:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("body_sha256") != fingerprint:
        return ("conflict", {})
    job_id = parsed.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        return None
    return ("replay", parsed)


async def claim_job_idempotency_async(
    redis_client: Any,
    *,
    scope: str | None,
    key: str | None,
    fingerprint: str,
    job_id: str,
) -> IdempotencyClaim:
    """Claim one logical submission or return the existing job id."""
    if not settings.JOB_IDEMPOTENCY_ENABLED or key is None or scope is None:
        return IdempotencyClaim(outcome="disabled")
    redis_key = _redis_key(scope, key)
    try:
        raw = await redis_client.eval(
            _CLAIM_SCRIPT,
            1,
            redis_key,
            _claim_value(job_id, fingerprint),
            settings.JOB_IDEMPOTENCY_CLAIM_TTL_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - availability over dedupe
        logger.warning(
            "Job idempotency claim unavailable",
            extra={"error_type": type(exc).__name__},
        )
        return IdempotencyClaim(outcome="unavailable")

    won = bool(int(raw[0])) if raw else False
    if won:
        return IdempotencyClaim(outcome="claimed", job_id=job_id)
    existing = _parse_existing(raw[1] if raw and len(raw) > 1 else None, fingerprint)
    if existing is None:
        # A malformed/stale value is not trustworthy; let the normal path run
        # rather than deadlocking every retry behind it.
        return IdempotencyClaim(outcome="unavailable")
    outcome, parsed = existing
    if outcome == "conflict":
        return IdempotencyClaim(outcome="conflict")
    return IdempotencyClaim(
        outcome="replay",
        job_id=str(parsed.get("job_id")),
        estimated_time=(
            int(parsed["estimated_time"])
            if isinstance(parsed.get("estimated_time"), int)
            else None
        ),
        message=(
            parsed.get("message")
            if isinstance(parsed.get("message"), str)
            else None
        ),
    )


async def complete_job_idempotency_async(
    redis_client: Any,
    *,
    scope: str | None,
    key: str | None,
    job_id: str,
    fingerprint: str,
    estimated_time: int | None,
    message: str,
) -> None:
    """Retain the accepted response for the replay window. Best effort."""
    if not settings.JOB_IDEMPOTENCY_ENABLED or key is None or scope is None:
        return
    try:
        await redis_client.eval(
            _COMPLETE_SCRIPT,
            1,
            _redis_key(scope, key),
            job_id,
            _completed_value(
                job_id=job_id,
                fingerprint=fingerprint,
                estimated_time=estimated_time,
                message=message,
            ),
            settings.JOB_IDEMPOTENCY_RESULT_TTL_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - TTL handles a lost completion
        logger.warning(
            "Job idempotency completion failed",
            extra={"error_type": type(exc).__name__},
        )


async def release_job_idempotency_async(
    redis_client: Any,
    *,
    scope: str | None,
    key: str | None,
    job_id: str,
) -> None:
    """Release a claim that never reached a dispatch intent. Idempotent."""
    if not settings.JOB_IDEMPOTENCY_ENABLED or key is None or scope is None:
        return
    try:
        await redis_client.eval(
            _RELEASE_SCRIPT,
            1,
            _redis_key(scope, key),
            job_id,
        )
    except Exception as exc:  # noqa: BLE001 - claim TTL bounds a lost release
        logger.warning(
            "Job idempotency release failed",
            extra={"error_type": type(exc).__name__},
        )
