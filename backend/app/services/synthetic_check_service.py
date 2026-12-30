"""Append-only production synthetic check results and status.

The production launch smoke script is the only writer. It posts a signed,
bounded, allowlisted payload to ``POST /internal/synthetic-runs`` only when
ingestion is explicitly configured. Rows are append-only: migration 0122 adds
a trigger rejecting UPDATE and DELETE, and no API exposes either operation.

Stored data is intentionally narrow: run/check identifiers, timing, status,
an allowlisted failure code and a sanitized bounded failure summary. Endpoint
URLs, request/response bodies, headers, cookies, credentials, email addresses
and document content are never accepted or returned.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..database import models

TOOL_PRODUCTION_LAUNCH_SMOKE = "production-launch-smoke"
ALLOWED_TOOLS: frozenset[str] = frozenset({TOOL_PRODUCTION_LAUNCH_SMOKE})
ALLOWED_ENVIRONMENTS: frozenset[str] = frozenset({"production"})
ALLOWED_STATUSES: frozenset[str] = frozenset({"passed", "failed", "skipped"})

SYNTHETIC_TIMESTAMP_HEADER = "x-latexy-synthetic-timestamp"
SYNTHETIC_SIGNATURE_HEADER = "x-latexy-synthetic-signature"

MAX_CHECKS_PER_RUN = 100
MAX_LATENCY_MS = 3_600_000
MAX_RUN_KEY_LENGTH = 120
MAX_CHECK_KEY_LENGTH = 96
MAX_FAILURE_CODE_LENGTH = 120
MAX_FAILURE_SUMMARY_LENGTH = 240
HISTORY_LIMIT = 20
_MIN_INGEST_SECRET_LENGTH = 32
_PLACEHOLDER_SECRET_MARKERS = (
    "generate_with_openssl",
    "placeholder",
    "changeme",
    "change_me",
    "replace_with",
    "your_",
    "example",
)
_MAX_FUTURE_OBSERVED_SKEW_SECONDS = 300

RUN_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$")
CHECK_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9._-]{1,95}$")
FAILURE_CODE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$")
_SIGNATURE_HEX_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_TIMESTAMP_PATTERN = re.compile(r"^[0-9]{1,12}$")

SYNTHETIC_RUNBOOK_URL = (
    "https://github.com/sanskarpan/Latexy/blob/main/"
    "docs/observability/runbooks.md#synthetic-production-checks"
)

_URL_PATTERN = re.compile(
    r"(?i)(?:\b(?:https?|ftp|file|data|javascript|mailto):|(?:\bwww\.))"
)
_EMAIL_PATTERN = re.compile(
    r"(?i)\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
)
_SECRET_PATTERN = re.compile(
    r"(?i)(?:"
    r"\bbearer\s+[A-Za-z0-9._~+/=-]{4,}|"
    r"\bbasic\s+[A-Za-z0-9+/=]{8,}|"
    r"(?:password|passwd|secret|token|authorization|cookie|credential|"
    r"api[\s_-]?key|access[\s_-]?key|private[\s_-]?key|client[\s_-]?secret|"
    r"webhook[\s_-]?secret)|"
    r"\b(?:sk|pk|rk)[-_][A-Za-z0-9]{8,}|"
    r"\bgh[pousr]_[A-Za-z0-9]{8,}|"
    r"\bxox[baprs]-[A-Za-z0-9-]{6,}|"
    r"\bAKIA[0-9A-Z]{12,}"
    r")"
)
_HTML_PATTERN = re.compile(r"(?i)<|>|&(?:lt|gt|amp|quot|#\d+|#x[0-9a-f]+);")
_LATEX_PATTERN = re.compile(r"[\\{}$]")


@dataclass(frozen=True)
class ExpectedCheck:
    check_key: str
    label: str
    required: bool


# Canonical evidence check keys emitted by
# scripts/qa/production-launch-smoke.mjs. The server keeps this catalog so a
# missing/never-run required check is surfaced explicitly instead of disappearing
# from the dashboard.
EXPECTED_CHECKS: tuple[ExpectedCheck, ...] = (
    ExpectedCheck("backend.health", "Backend health", True),
    ExpectedCheck("backend.readyz", "Backend readiness", True),
    ExpectedCheck("backend.jobs-health", "Job system health", True),
    ExpectedCheck(
        "backend.entitlements",
        "Effective entitlements (anonymous, quotas omitted)",
        True,
    ),
    ExpectedCheck(
        "backend.templates", "Template catalog and sample assets", True
    ),
    ExpectedCheck(
        "backend.subscription-plans", "Subscription catalog and quotas", True
    ),
    ExpectedCheck(
        "backend.protected.resumes", "Protected resumes API", True
    ),
    ExpectedCheck(
        "backend.protected.developer-keys", "Protected developer keys API", True
    ),
    ExpectedCheck(
        "backend.protected.tracker-applications",
        "Protected tracker applications API",
        True,
    ),
    ExpectedCheck(
        "frontend.deployment-identity", "Frontend deployment identity", True
    ),
    ExpectedCheck("frontend.home", "Public home page", True),
    ExpectedCheck("frontend.pricing", "Public pricing page", True),
    ExpectedCheck("frontend.templates", "Public templates page", True),
    ExpectedCheck("frontend.try", "Public studio page", True),
    ExpectedCheck("frontend.login", "Login page", True),
    ExpectedCheck("frontend.faq", "FAQ page", True),
    ExpectedCheck("frontend.privacy", "Privacy page", True),
    ExpectedCheck("frontend.terms", "Terms page", True),
    ExpectedCheck("frontend.robots", "robots.txt", True),
    ExpectedCheck("frontend.sitemap", "sitemap.xml", True),
    ExpectedCheck("frontend.llms", "llms.txt", True),
    ExpectedCheck(
        "optional.guest-compile",
        "Anonymous studio compile (consumes one trial)",
        False,
    ),
    ExpectedCheck(
        "optional.account",
        "Authenticated workspace compile/download/save/reload",
        False,
    ),
    ExpectedCheck(
        "optional.deep-ats",
        "Synthetic deep ATS analysis to terminal state",
        False,
    ),
    ExpectedCheck(
        "optional.share",
        "Public share link rendered in incognito context",
        False,
    ),
)

EXPECTED_CHECKS_BY_KEY: dict[str, ExpectedCheck] = {
    entry.check_key: entry for entry in EXPECTED_CHECKS
}
EXPECTED_CHECK_KEYS: frozenset[str] = frozenset(EXPECTED_CHECKS_BY_KEY)
REQUIRED_CHECK_KEYS: frozenset[str] = frozenset(
    entry.check_key for entry in EXPECTED_CHECKS if entry.required
)


class SyntheticCheckValidationError(ValueError):
    """A bounded input contract violation; never includes the rejected value."""


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def configured_synthetic_check_secret(value: str | None = None) -> str | None:
    """Return a usable ingest secret, or None when unset/insecure/placeholder."""
    candidate = settings.SYNTHETIC_CHECK_INGEST_SECRET if value is None else value
    if not isinstance(candidate, str):
        return None
    cleaned = candidate.strip()
    if len(cleaned) < _MIN_INGEST_SECRET_LENGTH:
        return None
    lower = cleaned.lower()
    if any(marker in lower for marker in _PLACEHOLDER_SECRET_MARKERS):
        return None
    return cleaned


def _reject_unsafe_text(value: str, field_name: str) -> None:
    if not value.isascii():
        raise SyntheticCheckValidationError(f"{field_name} must be ASCII")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise SyntheticCheckValidationError(
            f"{field_name} must not contain control characters"
        )
    if (
        _URL_PATTERN.search(value)
        or _EMAIL_PATTERN.search(value)
        or _SECRET_PATTERN.search(value)
        or _HTML_PATTERN.search(value)
        or _LATEX_PATTERN.search(value)
    ):
        raise SyntheticCheckValidationError(
            f"{field_name} contains disallowed content"
        )


def _validate_run_key(value: str) -> str:
    if not isinstance(value, str):
        raise SyntheticCheckValidationError("run_key must be a string")
    cleaned = value.strip()
    if not cleaned or not RUN_KEY_PATTERN.fullmatch(cleaned):
        raise SyntheticCheckValidationError(
            "run_key must be 1-120 ASCII letters, digits, '.', '_', ':' or '-'"
        )
    _reject_unsafe_text(cleaned, "run_key")
    return cleaned


def _validate_check_key(value: str) -> ExpectedCheck:
    if not isinstance(value, str):
        raise SyntheticCheckValidationError("check_key must be a string")
    cleaned = value.strip()
    if (
        not cleaned
        or len(cleaned) > MAX_CHECK_KEY_LENGTH
        or not CHECK_KEY_PATTERN.fullmatch(cleaned)
    ):
        raise SyntheticCheckValidationError("check_key is invalid")
    expected = EXPECTED_CHECKS_BY_KEY.get(cleaned)
    if expected is None:
        raise SyntheticCheckValidationError(
            "check_key is not in the expected synthetic check catalog"
        )
    return expected


def _validate_failure_code(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SyntheticCheckValidationError("failure_code must be a string")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_FAILURE_CODE_LENGTH or not FAILURE_CODE_PATTERN.fullmatch(
        cleaned
    ):
        raise SyntheticCheckValidationError(
            "failure_code must be a bounded identifier"
        )
    _reject_unsafe_text(cleaned, "failure_code")
    return cleaned


def _validate_failure_summary(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SyntheticCheckValidationError("failure_summary must be a string")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_FAILURE_SUMMARY_LENGTH:
        raise SyntheticCheckValidationError(
            "failure_summary must be at most 240 characters"
        )
    _reject_unsafe_text(cleaned, "failure_summary")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > MAX_FAILURE_SUMMARY_LENGTH:
        raise SyntheticCheckValidationError(
            "failure_summary must be at most 240 characters"
        )
    return cleaned


def safe_failure_summary(value: str | None) -> str | None:
    """Return a stored summary only if it still satisfies the read contract."""
    if value is None:
        return None
    try:
        return _validate_failure_summary(value)
    except SyntheticCheckValidationError:
        return "redacted"


def safe_failure_code(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return _validate_failure_code(value)
    except SyntheticCheckValidationError:
        return None


class SyntheticCheckEntry(BaseModel):
    """One allowlisted check result; unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")

    check_key: str
    required: bool
    status: Literal["passed", "failed", "skipped"]
    latency_ms: int | None = Field(default=None, ge=0, le=MAX_LATENCY_MS)
    observed_at: AwareDatetime
    failure_code: str | None = None
    failure_summary: str | None = None

    @field_validator("check_key")
    @classmethod
    def _check_key(cls, value: str) -> str:
        expected = _validate_check_key(value)
        return expected.check_key

    @field_validator("required")
    @classmethod
    def _required(cls, value: bool, info: Any) -> bool:
        # Keep required tied to the server catalog instead of trusting a caller
        # to downgrade a required probe or promote an optional one.
        check_key = info.data.get("check_key")
        expected = EXPECTED_CHECKS_BY_KEY.get(check_key)
        if expected is not None and bool(value) != expected.required:
            raise ValueError("required does not match the server catalog")
        return bool(value)

    @field_validator("observed_at")
    @classmethod
    def _observed_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("observed_at must include a UTC offset")
        normalized = _as_utc(value)
        if normalized > datetime.now(timezone.utc) + timedelta(
            seconds=_MAX_FUTURE_OBSERVED_SKEW_SECONDS
        ):
            raise ValueError("observed_at must not be in the future")
        return normalized

    @field_validator("failure_code")
    @classmethod
    def _failure_code(cls, value: str | None) -> str | None:
        return _validate_failure_code(value)

    @field_validator("failure_summary")
    @classmethod
    def _failure_summary(cls, value: str | None) -> str | None:
        return _validate_failure_summary(value)


class SyntheticRunIngestRequest(BaseModel):
    """Signed internal ingestion payload; top-level extra keys are forbidden."""

    model_config = ConfigDict(extra="forbid")

    run_key: str
    tool: Literal["production-launch-smoke"]
    environment: Literal["production"]
    checks: list[SyntheticCheckEntry] = Field(
        min_length=1, max_length=MAX_CHECKS_PER_RUN
    )

    @field_validator("run_key")
    @classmethod
    def _run_key(cls, value: str) -> str:
        return _validate_run_key(value)


def validation_error_details(exc: ValidationError) -> list[dict[str, Any]]:
    """Pydantic errors without echoing input values (which may be sensitive)."""
    details: list[dict[str, Any]] = []
    for error in exc.errors():
        details.append(
            {
                "loc": list(error.get("loc", ())),
                "msg": str(error.get("msg", "Invalid value")),
                "type": str(error.get("type", "value_error")),
            }
        )
    return details


def sign_synthetic_payload(
    secret: str, timestamp: str | int, payload: bytes
) -> str:
    """Compute lowercase hex HMAC-SHA256 over ``timestamp.raw_body``."""
    message = str(timestamp).encode("ascii") + b"." + payload
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_synthetic_signature(
    payload: bytes,
    *,
    timestamp: str | None,
    signature: str | None,
    secret: str | None = None,
    now: float | None = None,
    tolerance_seconds: int | None = None,
) -> bool:
    """Validate headers and the replay window before constant-time compare."""
    active_secret = configured_synthetic_check_secret(
        settings.SYNTHETIC_CHECK_INGEST_SECRET if secret is None else secret
    )
    if not active_secret or timestamp is None or signature is None:
        return False
    if not isinstance(timestamp, str) or not isinstance(signature, str):
        return False
    # Reject non-ASCII and non-lowercase-hex material before compare_digest,
    # which raises TypeError for non-ASCII str inputs.
    if not timestamp.isascii() or not signature.isascii():
        return False
    if not _SIGNATURE_HEX_PATTERN.fullmatch(signature):
        return False
    if not _TIMESTAMP_PATTERN.fullmatch(timestamp):
        return False
    signed_at = int(timestamp)
    tolerance = (
        settings.SYNTHETIC_CHECK_SIGNATURE_TOLERANCE_SECONDS
        if tolerance_seconds is None
        else tolerance_seconds
    )
    current_time = time.time() if now is None else now
    if abs(current_time - signed_at) > tolerance:
        return False
    expected = sign_synthetic_payload(active_secret, timestamp, payload)
    return hmac.compare_digest(expected, signature)


def _dedupe_entries(entries: list[SyntheticCheckEntry]) -> list[SyntheticCheckEntry]:
    """Keep the first occurrence of each check_key deterministically."""
    seen: set[str] = set()
    unique: list[SyntheticCheckEntry] = []
    for entry in entries:
        if entry.check_key in seen:
            continue
        seen.add(entry.check_key)
        unique.append(entry)
    return unique


async def ingest_synthetic_run(
    db: AsyncSession,
    payload: SyntheticRunIngestRequest,
) -> dict[str, Any]:
    """Append a run's checks idempotently and return bounded count summary."""
    unique_entries = _dedupe_entries(payload.checks)
    rows = [
        {
            "id": str(uuid4()),
            "run_key": payload.run_key,
            "tool": payload.tool,
            "environment": payload.environment,
            "check_key": entry.check_key,
            "required": entry.required,
            "status": entry.status,
            "latency_ms": entry.latency_ms,
            "observed_at": _as_utc(entry.observed_at),
            "failure_code": entry.failure_code,
            "failure_summary": entry.failure_summary,
        }
        for entry in unique_entries
    ]
    inserted = 0
    if rows:
        result = await db.execute(
            pg_insert(models.SyntheticCheckResult)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["run_key", "check_key"])
            .returning(models.SyntheticCheckResult.id)
        )
        inserted = len(result.scalars().all())
    unique_count = len(unique_entries)
    existing = unique_count - inserted
    if inserted == unique_count:
        status = "recorded"
    elif inserted == 0:
        status = "unchanged"
    else:
        status = "partial"
    return {
        "status": status,
        "run_key": payload.run_key,
        "tool": payload.tool,
        "environment": payload.environment,
        "checks_received": len(payload.checks),
        "checks_unique": unique_count,
        "duplicates_deduped": len(payload.checks) - unique_count,
        "inserted": inserted,
        "existing": existing,
    }


async def _latest_rows_by_check(
    db: AsyncSession,
) -> dict[str, models.SyntheticCheckResult]:
    rows = (
        await db.execute(
            select(models.SyntheticCheckResult)
            .distinct(models.SyntheticCheckResult.check_key)
            .where(
                models.SyntheticCheckResult.tool == TOOL_PRODUCTION_LAUNCH_SMOKE,
                models.SyntheticCheckResult.environment == "production",
            )
            .order_by(
                models.SyntheticCheckResult.check_key.asc(),
                models.SyntheticCheckResult.observed_at.desc(),
                models.SyntheticCheckResult.created_at.desc(),
                models.SyntheticCheckResult.id.desc(),
            )
        )
    ).scalars().all()
    return {row.check_key: row for row in rows}


def _serialize_history_row(
    row: models.SyntheticCheckResult,
) -> dict[str, Any]:
    return {
        "run_key": row.run_key,
        "check_key": row.check_key,
        "required": bool(row.required),
        "status": row.status,
        "latency_ms": row.latency_ms,
        "observed_at": _utc_iso(row.observed_at),
        "created_at": _utc_iso(row.created_at),
        "failure_code": safe_failure_code(row.failure_code),
        "failure_summary": safe_failure_summary(row.failure_summary),
    }


async def build_synthetic_checks_status(
    db: AsyncSession,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return the catalog-merged status, bounded history and policy metadata."""
    generated = _as_utc(now) if now is not None else datetime.now(timezone.utc)
    stale_after = max(1, int(settings.SYNTHETIC_STALE_AFTER_SECONDS))
    latest = await _latest_rows_by_check(db)

    checks: list[dict[str, Any]] = []
    counts = {
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "missing": 0,
        "stale": 0,
        "required_passed": 0,
        "required_failed": 0,
        "required_skipped": 0,
        "required_missing": 0,
        "required_stale": 0,
    }
    last_run_at: datetime | None = None
    for expected in EXPECTED_CHECKS:
        row = latest.get(expected.check_key)
        if row is None:
            age_seconds: int | None = None
            stale = False
            missing = True
            status = "never_run"
            last_run = None
            latency_ms = None
            failure_code = None
            failure_summary = None
            run_key = None
        else:
            observed_at = _as_utc(row.observed_at)
            age_seconds = max(0, int((generated - observed_at).total_seconds()))
            stale = age_seconds > stale_after
            missing = False
            status = row.status
            last_run = observed_at
            latency_ms = row.latency_ms
            failure_code = safe_failure_code(row.failure_code)
            failure_summary = safe_failure_summary(row.failure_summary)
            run_key = row.run_key
            if last_run_at is None or observed_at > last_run_at:
                last_run_at = observed_at

        if missing:
            counts["missing"] += 1
            if expected.required:
                counts["required_missing"] += 1
        else:
            if status in {"passed", "failed", "skipped"}:
                counts[status] += 1
                if expected.required:
                    counts[f"required_{status}"] += 1
            if stale:
                counts["stale"] += 1
                if expected.required:
                    counts["required_stale"] += 1

        checks.append(
            {
                "check_key": expected.check_key,
                "label": expected.label,
                "required": expected.required,
                "status": status,
                "missing": missing,
                "stale": stale,
                "last_run_at": _utc_iso(last_run) if last_run else None,
                "age_seconds": age_seconds,
                "latency_ms": latency_ms,
                "failure_code": failure_code,
                "failure_summary": failure_summary,
                "run_key": run_key,
                "runbook_url": SYNTHETIC_RUNBOOK_URL,
            }
        )

    history_rows = (
        await db.execute(
            select(models.SyntheticCheckResult)
            .where(
                models.SyntheticCheckResult.tool == TOOL_PRODUCTION_LAUNCH_SMOKE,
                models.SyntheticCheckResult.environment == "production",
            )
            .order_by(
                models.SyntheticCheckResult.observed_at.desc(),
                models.SyntheticCheckResult.created_at.desc(),
                models.SyntheticCheckResult.id.desc(),
            )
            .limit(HISTORY_LIMIT)
        )
    ).scalars().all()

    required_total = sum(1 for entry in EXPECTED_CHECKS if entry.required)
    optional_total = len(EXPECTED_CHECKS) - required_total
    required_healthy = (
        counts["required_passed"] == required_total
        and counts["required_missing"] == 0
        and counts["required_failed"] == 0
        and counts["required_skipped"] == 0
        and counts["required_stale"] == 0
    )
    has_optional_failure = any(
        not check["required"] and check["status"] == "failed" for check in checks
    )
    healthy = required_healthy and not has_optional_failure
    if healthy:
        overall_status = "healthy"
    elif counts["required_failed"] or counts["failed"]:
        overall_status = "failed"
    elif counts["required_missing"]:
        overall_status = "missing"
    elif counts["required_stale"] or counts["stale"]:
        overall_status = "stale"
    else:
        overall_status = "degraded"

    summary = {
        "expected": len(EXPECTED_CHECKS),
        "required": required_total,
        "optional": optional_total,
        **counts,
        "healthy": healthy,
        "ok": healthy,
        "status": overall_status,
        "last_run_at": _utc_iso(last_run_at) if last_run_at else None,
    }

    return {
        "generated_at": _utc_iso(generated),
        "environment": "production",
        "stale_after_seconds": stale_after,
        "policy": {
            "stale_after_seconds": stale_after,
            "minimum_expected_checks": len(EXPECTED_CHECKS),
            "minimum_required_checks": required_total,
            "history_limit": HISTORY_LIMIT,
            "timezone": "UTC",
        },
        "catalog": {
            "total": len(EXPECTED_CHECKS),
            "required": required_total,
            "optional": optional_total,
            "check_keys": [entry.check_key for entry in EXPECTED_CHECKS],
        },
        "summary": summary,
        "checks": checks,
        "recent_history": [
            _serialize_history_row(row) for row in history_rows
        ],
        "read_only": True,
    }


def _synthetic_never_run_signal(
    *, required_missing: int, stale_after_seconds: int
) -> dict[str, Any]:
    return {
        "kind": "synthetic.check",
        "severity": "high",
        "owner": "Platform",
        "title": "Required synthetic checks have never run",
        "dedupe_key": "synthetic.check.never_run",
        "payload": {
            "check_key": "all.required",
            "status": "never_run",
            "age_seconds": None,
            "stale_after_seconds": stale_after_seconds,
            "count": required_missing,
            "required_missing": required_missing,
        },
        "runbook_url": SYNTHETIC_RUNBOOK_URL,
    }


def _synthetic_signal(
    *,
    check_key: str,
    status: str,
    severity: str,
    age_seconds: int | None,
    stale_after_seconds: int,
) -> dict[str, Any]:
    title_status = status.replace("_", " ")
    return {
        "kind": "synthetic.check",
        "severity": severity,
        "owner": "Platform",
        "title": f"Required synthetic check {check_key} is {title_status}",
        "dedupe_key": f"synthetic.check.{check_key}",
        "payload": {
            "check_key": check_key,
            "status": status,
            "age_seconds": age_seconds,
            "stale_after_seconds": stale_after_seconds,
            "count": 1,
        },
        "runbook_url": SYNTHETIC_RUNBOOK_URL,
    }


async def collect_synthetic_alert_signals(
    db: AsyncSession,
    now: datetime,
) -> list[dict[str, Any]]:
    """One aggregate-safe signal per unhealthy required catalog check.

    Missing/never-run/failed/stale required checks alert. Optional checks and
    fresh required passes do not. Payloads never include failure summaries,
    URLs, run keys, credentials or request bodies. A fresh pass removes the
    signal so the existing evaluator auto-resolves it.
    """
    if configured_synthetic_check_secret() is None:
        return []
    current = _as_utc(now)
    stale_after = max(1, int(settings.SYNTHETIC_STALE_AFTER_SECONDS))
    latest = await _latest_rows_by_check(db)
    required_rows_present = any(
        key in REQUIRED_CHECK_KEYS for key in latest
    )
    if not required_rows_present:
        return [
            _synthetic_never_run_signal(
                required_missing=len(REQUIRED_CHECK_KEYS),
                stale_after_seconds=stale_after,
            )
        ]
    signals: list[dict[str, Any]] = []
    for expected in EXPECTED_CHECKS:
        if not expected.required:
            continue
        row = latest.get(expected.check_key)
        if row is None:
            signals.append(
                _synthetic_signal(
                    check_key=expected.check_key,
                    status="never_run",
                    severity="high",
                    age_seconds=None,
                    stale_after_seconds=stale_after,
                )
            )
            continue
        observed_at = _as_utc(row.observed_at)
        age_seconds = max(0, int((current - observed_at).total_seconds()))
        if row.status in {"failed", "skipped"}:
            signals.append(
                _synthetic_signal(
                    check_key=expected.check_key,
                    status=row.status,
                    severity="high",
                    age_seconds=age_seconds,
                    stale_after_seconds=stale_after,
                )
            )
        elif age_seconds > stale_after:
            signals.append(
                _synthetic_signal(
                    check_key=expected.check_key,
                    status="stale",
                    severity="medium",
                    age_seconds=age_seconds,
                    stale_after_seconds=stale_after,
                )
            )
    return signals
