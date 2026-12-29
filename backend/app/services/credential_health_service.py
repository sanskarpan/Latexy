"""Read-only admin credential health metadata.

This service reports strictly allowlisted metadata about configured provider
credentials: presence booleans, mode, validation evidence timestamps, rotation
status and webhook verification state. Secret values, prefixes, ciphertext,
fingerprints, tokens, raw provider errors and user identifiers are never
selected, logged or returned.

Only real credential-validation metadata can mark a credential verified or
failed. Aggregate telemetry is reported separately as informational usage
evidence:

* ``llm_call_attempts`` mixes BYOK and platform-key calls and records request
  outcomes (cancellations, timeouts, rate limits, invalid output), not credential
  validation, so it never marks a platform credential failed or opens an alert,
* ``billing_webhook_events`` records Dodo handler outcomes without the Dodo mode
  or signature-verification failures, so handler failures never prove the active
  webhook key is wrong and events cannot verify the active mode,
* ``email_delivery_events`` are signed per-message events, so delivery failures
  are not credential failures and successful delivery does not validate the
  Resend API key.

Evidence older than the provider's operator-maintained ``CREDENTIAL_ROTATED_AT``
entry is ignored for verification. Rotation/expiry state comes only from
operator-maintained allowlisted config maps. Without operator metadata, key age
and rotation status stay ``unknown``; the service never infers an age from
process start or the current clock alone.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..database import models

MIN_COHORT_SIZE = 5
MAX_EVIDENCE_COUNT = 100
EVIDENCE_WINDOW_DAYS = 30
LLM_FAILURE_WINDOW_DAYS = EVIDENCE_WINDOW_DAYS
ALLOWED_STATUSES = frozenset(
    {
        "ok",
        "configured_unverified",
        "missing",
        "incomplete",
        "validation_failed",
        "rotation_due",
        "expired",
        "unknown",
    }
)
ALLOWED_MODES = frozenset({"test", "live", "not_applicable"})
ALLOWED_WEBHOOK_STATUSES = frozenset(
    {"configured", "unconfigured", "verified", "not_applicable"}
)
ALLOWED_ROTATION_STATUSES = frozenset({"ok", "rotation_due", "expired", "unknown"})
ALLOWED_VALIDATION_SOURCES = frozenset(
    {
        "billing_webhook_event",
        "email_delivery_event",
        "none",
    }
)

AI_PROVIDER_KEY_FIELDS: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "gemini": "GEMINI_API_KEY",
}
AI_PROVIDER_ORDER = ("openai", "anthropic", "openrouter", "gemini")
OAUTH_PROVIDER_ORDER = ("github", "dropbox", "google_drive", "zotero", "mendeley")
INFRASTRUCTURE_PROVIDERS = ("database", "redis", "storage", "api_key_encryption")
ALLOWED_PROVIDER_IDS = frozenset(
    {
        "dodo",
        "resend",
        *AI_PROVIDER_ORDER,
        *OAUTH_PROVIDER_ORDER,
        *INFRASTRUCTURE_PROVIDERS,
    }
)
BYOK_PROVIDER_ALLOWLIST = frozenset({"openai", "anthropic", "openrouter", "gemini"})

DISPLAY_NAMES: dict[str, str] = {
    "dodo": "Dodo Payments",
    "resend": "Resend",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "openrouter": "OpenRouter",
    "gemini": "Google Gemini",
    "github": "GitHub",
    "dropbox": "Dropbox",
    "google_drive": "Google Drive",
    "zotero": "Zotero",
    "mendeley": "Mendeley",
    "database": "PostgreSQL",
    "redis": "Redis",
    "storage": "Object storage",
    "api_key_encryption": "API key encryption",
}

EMAIL_SUCCESS_EVENT_TYPES = ("email.sent", "email.delivered")
EMAIL_FAILURE_EVENT_TYPES = (
    "email.bounced",
    "email.complained",
    "email.delivery_delayed",
    "email.failed",
    "email.suppressed",
)
ALLOWED_LLM_ERROR_CLASSES = frozenset(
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

NO_TELEMETRY_NOTE = (
    "No usage telemetry is collected for this provider; configured credentials "
    "remain configured_unverified until real credential validation evidence exists."
)
LLM_TELEMETRY_NOTE = (
    "LLM call-attempt telemetry over the last 30 days is informational usage "
    "evidence only. BYOK and platform-key calls cannot be separated in "
    "llm_call_attempts, and cancellations, timeouts, rate limits or invalid "
    "output never prove a platform credential is invalid."
)
BILLING_TELEMETRY_NOTE = (
    "Dodo billing webhook handler outcomes over the last 30 days are informational "
    "only. billing_webhook_events does not record the active Dodo mode or signature "
    "failures, so handler failures never prove the webhook key is wrong and events "
    "never verify the active credential."
)
EMAIL_TELEMETRY_NOTE = (
    "Resend email delivery events over the last 30 days are signed per-message "
    "outcomes, not credential validation. Per-message failures (including "
    "email.failed) never prove the Resend API key or webhook secret is invalid."
)


def _utc(value: datetime | None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    parsed = _as_utc(value)
    return parsed.isoformat() if parsed is not None else None


def _parse_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        else:
            parsed = parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    # Reject implausible credential metadata dates and values that would
    # overflow datetime arithmetic later (e.g. year 0001 or 9999).
    if parsed.year < 1970 or parsed.year > 2100:
        return None
    return parsed


def _parse_provider_time_map_detail(raw: Any) -> dict[str, Any]:
    """Parse a provider -> ISO timestamp map without ever echoing raw values.

    Returns the valid values plus allowlisted invalid metadata flags. A raw
    mapping error (bad JSON, non-object, oversized value) is ``global_invalid``;
    invalid values for known providers are recorded by provider id only.
    """
    result: dict[str, Any] = {
        "values": {},
        "invalid": False,
        "global_invalid": False,
        "invalid_providers": set(),
    }
    if raw is None:
        return result
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return result
        if len(text) > 20_000:
            result["invalid"] = True
            result["global_invalid"] = True
            return result
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            result["invalid"] = True
            result["global_invalid"] = True
            return result
    elif isinstance(raw, Mapping):
        data = raw
    else:
        result["invalid"] = True
        result["global_invalid"] = True
        return result
    if not isinstance(data, Mapping):
        result["invalid"] = True
        result["global_invalid"] = True
        return result
    for key, value in data.items():
        if not isinstance(key, str):
            result["invalid"] = True
            continue
        provider = key.strip().lower()
        if provider not in ALLOWED_PROVIDER_IDS:
            result["invalid"] = True
            continue
        timestamp = _parse_timestamp(value)
        if timestamp is None:
            result["invalid"] = True
            result["invalid_providers"].add(provider)
            continue
        result["values"][provider] = timestamp
    return result


def _parse_provider_time_map(raw: Any) -> dict[str, datetime]:
    """Parse an allowlisted provider -> ISO timestamp map without logging values."""
    return _parse_provider_time_map_detail(raw)["values"]


def _metadata_invalid_for(detail: Mapping[str, Any], provider: str) -> bool:
    if detail.get("global_invalid"):
        return True
    invalid_providers = detail.get("invalid_providers") or set()
    return provider in invalid_providers


def _empty_metadata_detail(
    legacy_map: Mapping[str, datetime] | None = None,
) -> dict[str, Any]:
    return {
        "values": dict(legacy_map or {}),
        "invalid": False,
        "global_invalid": False,
        "invalid_providers": set(),
    }


def _resolve_metadata_details(
    rotation_detail: Mapping[str, Any] | None,
    expiry_detail: Mapping[str, Any] | None,
    rotated_at_map: Mapping[str, datetime] | None,
    expires_at_map: Mapping[str, datetime] | None,
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    return (
        rotation_detail
        if rotation_detail is not None
        else _empty_metadata_detail(rotated_at_map),
        expiry_detail
        if expiry_detail is not None
        else _empty_metadata_detail(expires_at_map),
    )


def _rotation_metadata(
    provider: str,
    *,
    now: datetime,
    rotated_at_map: Mapping[str, datetime],
    expires_at_map: Mapping[str, datetime],
    max_age_days: int,
) -> dict[str, Any]:
    rotated_at = rotated_at_map.get(provider)
    expires_at = expires_at_map.get(provider)
    try:
        expired = bool(expires_at is not None and expires_at <= now)
    except (OverflowError, TypeError, ValueError):
        expires_at = None
        expired = False
    if rotated_at is None:
        return {
            "rotated_at": None,
            "key_age_days": None,
            "rotation_due_at": None,
            "rotation_due": False,
            "rotation_status": "expired" if expired else "unknown",
            "rotation_source": "unknown",
            "max_age_days": max_age_days,
            "expires_at": _iso(expires_at),
            "expired": expired,
        }
    try:
        age_seconds = (now - rotated_at).total_seconds()
        key_age_days = max(0, int(age_seconds // 86_400))
        due_at = rotated_at + timedelta(days=max_age_days)
        rotation_due = now >= due_at
    except (OverflowError, ValueError):
        return {
            "rotated_at": None,
            "key_age_days": None,
            "rotation_due_at": None,
            "rotation_due": False,
            "rotation_status": "unknown",
            "rotation_source": "unknown",
            "max_age_days": max_age_days,
            "expires_at": None,
            "expired": False,
        }
    if expired:
        rotation_status = "expired"
    elif rotation_due:
        rotation_status = "rotation_due"
    else:
        rotation_status = "ok"
    return {
        "rotated_at": _iso(rotated_at),
        "key_age_days": key_age_days,
        "rotation_due_at": _iso(due_at),
        "rotation_due": rotation_due,
        "rotation_status": rotation_status,
        "rotation_source": "operator_metadata",
        "max_age_days": max_age_days,
        "expires_at": _iso(expires_at),
        "expired": expired,
    }


def _components(items: list[tuple[str, bool]]) -> list[dict[str, Any]]:
    return [
        {"name": str(name), "configured": bool(configured)}
        for name, configured in items
    ]


def _missing_components(components: list[dict[str, Any]]) -> list[str]:
    return [str(item["name"]) for item in components if not item["configured"]]


def _finalize_status(base_status: str, rotation: Mapping[str, Any]) -> str:
    if base_status == "missing":
        return base_status
    if rotation.get("expired"):
        return "expired"
    if base_status in {"incomplete", "unknown"}:
        return base_status
    if base_status == "validation_failed":
        return "validation_failed"
    if rotation.get("rotation_due"):
        return "rotation_due"
    return base_status


def _webhook_metadata(
    *,
    status: str,
    configured: bool,
    last_verified_at: datetime | None,
) -> dict[str, Any]:
    normalized_status = status if status in ALLOWED_WEBHOOK_STATUSES else "not_applicable"
    return {
        "status": normalized_status,
        "configured": bool(configured),
        "last_verified_at": _iso(last_verified_at),
    }


def _safe_evidence_classes(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    safe: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        name = item.get("class")
        if not isinstance(name, str) or not name:
            continue
        try:
            count = int(item.get("count") or 0)
        except (TypeError, ValueError):
            continue
        count = max(0, min(count, MAX_EVIDENCE_COUNT))
        if count <= 0:
            continue
        safe.append({"class": name[:64], "count": count})
    safe.sort(key=lambda entry: (-entry["count"], entry["class"]))
    return safe[:32]


def _usage_evidence(
    *,
    available: bool = False,
    success_count: int = 0,
    error_count: int = 0,
    error_classes: list[dict[str, Any]] | None = None,
    note: str = NO_TELEMETRY_NOTE,
) -> dict[str, Any]:
    return {
        "available": bool(available),
        "window_days": EVIDENCE_WINDOW_DAYS,
        "success_count": max(0, min(int(success_count or 0), MAX_EVIDENCE_COUNT)),
        "error_count": max(0, min(int(error_count or 0), MAX_EVIDENCE_COUNT)),
        "error_classes": _safe_evidence_classes(error_classes or []),
        "note": note,
    }


def _provider_row(
    *,
    provider: str,
    category: str,
    configured: bool,
    mode: str,
    status: str,
    components: list[dict[str, Any]],
    last_successful_validation: datetime | None,
    last_validation_source: str,
    last_validation_failure: datetime | None,
    recent_failure_count: int,
    failure_classes: list[dict[str, Any]],
    webhook_verification: dict[str, Any],
    rotation: dict[str, Any],
    usage_evidence: dict[str, Any] | None = None,
    invalid_rotation_metadata: bool = False,
    invalid_expiry_metadata: bool = False,
) -> dict[str, Any]:
    safe_mode = mode if mode in ALLOWED_MODES else "not_applicable"
    safe_status = status if status in ALLOWED_STATUSES else "unknown"
    safe_source = (
        last_validation_source
        if last_validation_source in ALLOWED_VALIDATION_SOURCES
        else "none"
    )
    safe_classes = _safe_evidence_classes(failure_classes)
    webhook = webhook_verification if isinstance(webhook_verification, Mapping) else {}
    webhook_status = str(webhook.get("status") or "not_applicable")
    if webhook_status not in ALLOWED_WEBHOOK_STATUSES:
        webhook_status = "not_applicable"
    webhook_last_verified = webhook.get("last_verified_at")
    if not isinstance(webhook_last_verified, str):
        webhook_last_verified = None
    safe_webhook = {
        "status": webhook_status,
        "configured": bool(webhook.get("configured")),
        "last_verified_at": webhook_last_verified,
    }
    evidence = usage_evidence if isinstance(usage_evidence, Mapping) else {}
    evidence_note = evidence.get("note")
    if not isinstance(evidence_note, str) or not evidence_note:
        evidence_note = NO_TELEMETRY_NOTE
    safe_evidence = {
        "available": bool(evidence.get("available")),
        "window_days": EVIDENCE_WINDOW_DAYS,
        "success_count": max(
            0, min(int(evidence.get("success_count") or 0), MAX_EVIDENCE_COUNT)
        ),
        "error_count": max(
            0, min(int(evidence.get("error_count") or 0), MAX_EVIDENCE_COUNT)
        ),
        "error_classes": _safe_evidence_classes(evidence.get("error_classes")),
        "note": evidence_note[:500],
    }
    return {
        "provider": provider,
        "display_name": DISPLAY_NAMES.get(provider, provider),
        "category": category,
        "configured": bool(configured),
        "mode": safe_mode,
        "status": safe_status,
        "components": components,
        "missing_components": _missing_components(components),
        "last_successful_validation": _iso(last_successful_validation),
        "last_validation_source": safe_source,
        "last_validation_failure": _iso(last_validation_failure),
        "recent_failure_count": max(0, min(int(recent_failure_count), MAX_EVIDENCE_COUNT)),
        "failure_classes": safe_classes,
        "usage_evidence": safe_evidence,
        "webhook_verification": safe_webhook,
        "rotation": rotation,
        "invalid_rotation_metadata": bool(invalid_rotation_metadata),
        "invalid_expiry_metadata": bool(invalid_expiry_metadata),
    }


async def _billing_row(
    db: AsyncSession,
    *,
    now: datetime,
    max_age_days: int,
    rotation_detail: Mapping[str, Any] | None = None,
    expiry_detail: Mapping[str, Any] | None = None,
    rotated_at_map: Mapping[str, datetime] | None = None,
    expires_at_map: Mapping[str, datetime] | None = None,
) -> dict[str, Any]:
    rotation_detail, expiry_detail = _resolve_metadata_details(
        rotation_detail, expiry_detail, rotated_at_map, expires_at_map
    )
    provider_clause = func.lower(func.trim(models.BillingWebhookEvent.provider)) == "dodo"
    event_time = func.coalesce(
        models.BillingWebhookEvent.processed_at,
        models.BillingWebhookEvent.received_at,
    )
    window_start = now - timedelta(days=EVIDENCE_WINDOW_DAYS)
    status_rows = (
        await db.execute(
            select(
                models.BillingWebhookEvent.status,
                func.count(models.BillingWebhookEvent.id),
            )
            .where(provider_clause, event_time >= window_start)
            .group_by(models.BillingWebhookEvent.status)
        )
    ).all()
    success_count = 0
    error_count = 0
    for event_status, count in status_rows:
        bounded = min(int(count or 0), MAX_EVIDENCE_COUNT)
        if str(event_status) == "processed":
            success_count += bounded
        elif str(event_status) == "failed":
            error_count += bounded
    success_count = min(success_count, MAX_EVIDENCE_COUNT)
    error_count = min(error_count, MAX_EVIDENCE_COUNT)
    error_classes = (
        [{"class": "webhook_handler_failure", "count": error_count}]
        if error_count > 0
        else []
    )

    api_key_configured = bool((settings.dodo_api_key or "").strip())
    webhook_key_configured = bool((settings.dodo_webhook_key or "").strip())
    components = _components(
        [
            ("api_key", api_key_configured),
            ("webhook_key", webhook_key_configured),
        ]
    )
    configured = api_key_configured and webhook_key_configured
    mode = (
        settings.normalized_dodo_mode
        if settings.normalized_dodo_mode in {"test", "live"}
        else "not_applicable"
    )

    if not configured:
        base_status = "missing" if not any(item["configured"] for item in components) else "incomplete"
    else:
        # BillingWebhookEvent has no mode/livemode column and stores no
        # signature-verification proof, so stored events are unknown-mode
        # evidence and cannot verify the active credential.
        base_status = "configured_unverified"

    rotated_at_map = rotation_detail.get("values") or {}
    expires_at_map = expiry_detail.get("values") or {}
    rotation = _rotation_metadata(
        "dodo",
        now=now,
        rotated_at_map=rotated_at_map,
        expires_at_map=expires_at_map,
        max_age_days=max_age_days,
    )
    status = _finalize_status(base_status, rotation)

    webhook_status = "configured" if webhook_key_configured else "unconfigured"
    return _provider_row(
        provider="dodo",
        category="billing",
        configured=configured,
        mode=mode,
        status=status,
        components=components,
        last_successful_validation=None,
        last_validation_source="none",
        last_validation_failure=None,
        recent_failure_count=0,
        failure_classes=[],
        usage_evidence=_usage_evidence(
            available=bool(status_rows),
            success_count=success_count,
            error_count=error_count,
            error_classes=error_classes,
            note=BILLING_TELEMETRY_NOTE,
        ),
        webhook_verification=_webhook_metadata(
            status=webhook_status,
            configured=webhook_key_configured,
            last_verified_at=None,
        ),
        rotation=rotation,
        invalid_rotation_metadata=_metadata_invalid_for(rotation_detail, "dodo"),
        invalid_expiry_metadata=_metadata_invalid_for(expiry_detail, "dodo"),
    )


async def _email_row(
    db: AsyncSession,
    *,
    now: datetime,
    max_age_days: int,
    rotation_detail: Mapping[str, Any] | None = None,
    expiry_detail: Mapping[str, Any] | None = None,
    rotated_at_map: Mapping[str, datetime] | None = None,
    expires_at_map: Mapping[str, datetime] | None = None,
) -> dict[str, Any]:
    rotation_detail, expiry_detail = _resolve_metadata_details(
        rotation_detail, expiry_detail, rotated_at_map, expires_at_map
    )
    provider_clause = func.lower(func.trim(models.EmailDeliveryEvent.provider)) == "resend"
    event_time = func.coalesce(
        models.EmailDeliveryEvent.occurred_at,
        models.EmailDeliveryEvent.received_at,
    )
    window_start = now - timedelta(days=EVIDENCE_WINDOW_DAYS)
    type_rows = (
        await db.execute(
            select(
                models.EmailDeliveryEvent.event_type,
                func.count(models.EmailDeliveryEvent.id),
            )
            .where(provider_clause, event_time >= window_start)
            .group_by(models.EmailDeliveryEvent.event_type)
        )
    ).all()
    success_count = 0
    error_count = 0
    failure_classes: list[dict[str, Any]] = []
    for event_type, count in type_rows:
        bounded = min(int(count or 0), MAX_EVIDENCE_COUNT)
        event_name = str(event_type)
        if event_name in EMAIL_SUCCESS_EVENT_TYPES:
            success_count += bounded
        elif event_name in EMAIL_FAILURE_EVENT_TYPES:
            error_count += bounded
            failure_classes.append({"class": event_name, "count": bounded})
    success_count = min(success_count, MAX_EVIDENCE_COUNT)
    error_count = min(error_count, MAX_EVIDENCE_COUNT)
    failure_classes.sort(key=lambda item: (-item["count"], item["class"]))

    rotated_at_map = rotation_detail.get("values") or {}
    expires_at_map = expiry_detail.get("values") or {}
    rotated_at = rotated_at_map.get("resend")
    webhook_evidence_stmt = select(func.max(event_time)).where(
        provider_clause, event_time >= window_start
    )
    if rotated_at is not None:
        webhook_evidence_stmt = webhook_evidence_stmt.where(event_time > rotated_at)
    last_event_at = (await db.execute(webhook_evidence_stmt)).scalar()
    last_event = _as_utc(last_event_at)

    api_key_configured = bool((settings.RESEND_API_KEY or "").strip())
    webhook_secret_configured = bool((settings.RESEND_WEBHOOK_SECRET or "").strip())
    components = _components(
        [
            ("resend_api_key", api_key_configured),
            ("resend_webhook_secret", webhook_secret_configured),
        ]
    )
    configured = api_key_configured
    email_provider = str(settings.EMAIL_PROVIDER or "").strip().lower()
    mode = "live" if settings.EMAIL_ENABLED and email_provider == "resend" else "not_applicable"

    if not api_key_configured:
        base_status = "incomplete" if webhook_secret_configured else "missing"
    elif not webhook_secret_configured:
        base_status = "incomplete"
    else:
        # Per-message delivery events never validate the Resend API key.
        base_status = "configured_unverified"

    rotation = _rotation_metadata(
        "resend",
        now=now,
        rotated_at_map=rotated_at_map,
        expires_at_map=expires_at_map,
        max_age_days=max_age_days,
    )
    status = _finalize_status(base_status, rotation)

    if not webhook_secret_configured:
        webhook_status = "unconfigured"
        webhook_last_verified = None
    elif mode == "live" and last_event is not None:
        # Events are persisted only after Svix signature verification and only
        # the active mode/provider is configured here; stale pre-rotation
        # events were excluded above.
        webhook_status = "verified"
        webhook_last_verified = last_event
    else:
        webhook_status = "configured"
        webhook_last_verified = None

    return _provider_row(
        provider="resend",
        category="email",
        configured=configured,
        mode=mode,
        status=status,
        components=components,
        last_successful_validation=None,
        last_validation_source="none",
        last_validation_failure=None,
        recent_failure_count=0,
        failure_classes=[],
        usage_evidence=_usage_evidence(
            available=bool(type_rows),
            success_count=success_count,
            error_count=error_count,
            error_classes=failure_classes,
            note=EMAIL_TELEMETRY_NOTE,
        ),
        webhook_verification=_webhook_metadata(
            status=webhook_status,
            configured=webhook_secret_configured,
            last_verified_at=webhook_last_verified,
        ),
        rotation=rotation,
        invalid_rotation_metadata=_metadata_invalid_for(rotation_detail, "resend"),
        invalid_expiry_metadata=_metadata_invalid_for(expiry_detail, "resend"),
    )


def _llm_failure_class(status: Any, error_class: Any) -> str:
    normalized_error = str(error_class or "").strip().lower()
    if normalized_error in ALLOWED_LLM_ERROR_CLASSES:
        return normalized_error
    normalized_status = str(status or "").strip().lower()
    if normalized_status in {"timeout", "cancelled"}:
        return normalized_status
    return "unknown"


async def _ai_rows(
    db: AsyncSession,
    *,
    now: datetime,
    max_age_days: int,
    rotation_detail: Mapping[str, Any] | None = None,
    expiry_detail: Mapping[str, Any] | None = None,
    rotated_at_map: Mapping[str, datetime] | None = None,
    expires_at_map: Mapping[str, datetime] | None = None,
) -> list[dict[str, Any]]:
    rotation_detail, expiry_detail = _resolve_metadata_details(
        rotation_detail, expiry_detail, rotated_at_map, expires_at_map
    )
    provider_expr = func.lower(func.trim(models.LLMCallAttempt.provider))
    window_start = now - timedelta(days=EVIDENCE_WINDOW_DAYS)
    telemetry_rows = (
        await db.execute(
            select(
                provider_expr,
                models.LLMCallAttempt.status,
                models.LLMCallAttempt.error_class,
                func.count(models.LLMCallAttempt.id),
            )
            .where(
                provider_expr.in_(AI_PROVIDER_ORDER),
                models.LLMCallAttempt.occurred_at >= window_start,
            )
            .group_by(
                provider_expr,
                models.LLMCallAttempt.status,
                models.LLMCallAttempt.error_class,
            )
        )
    ).all()

    telemetry: dict[str, dict[str, Any]] = {
        name: {"available": False, "success": 0, "errors": 0, "classes": {}}
        for name in AI_PROVIDER_ORDER
    }
    for provider, status_value, error_class, count in telemetry_rows:
        provider_name = str(provider)
        bucket = telemetry.get(provider_name)
        if bucket is None:
            continue
        bucket["available"] = True
        bounded = min(int(count or 0), MAX_EVIDENCE_COUNT)
        if str(status_value) == "success":
            bucket["success"] = min(MAX_EVIDENCE_COUNT, bucket["success"] + bounded)
            continue
        bucket["errors"] = min(MAX_EVIDENCE_COUNT, bucket["errors"] + bounded)
        failure_class = _llm_failure_class(status_value, error_class)
        if failure_class in ALLOWED_LLM_ERROR_CLASSES:
            bucket["classes"][failure_class] = min(
                MAX_EVIDENCE_COUNT,
                bucket["classes"].get(failure_class, 0) + bounded,
            )

    rotated_at_map = rotation_detail.get("values") or {}
    expires_at_map = expiry_detail.get("values") or {}
    rows: list[dict[str, Any]] = []
    for provider in AI_PROVIDER_ORDER:
        field_name = AI_PROVIDER_KEY_FIELDS[provider]
        key_value = getattr(settings, field_name, "")
        key_configured = bool(str(key_value or "").strip())
        components = _components([("api_key", key_configured)])
        configured = key_configured
        bucket = telemetry.get(provider) or {
            "available": False,
            "success": 0,
            "errors": 0,
            "classes": {},
        }
        failure_classes = [
            {"class": name, "count": count}
            for name, count in sorted(
                bucket["classes"].items(), key=lambda item: (-item[1], item[0])
            )
        ]
        if not configured:
            base_status = "missing"
        else:
            # LLM telemetry mixes BYOK and platform keys and records request
            # outcomes, not credential validation. Keep configured platform AI
            # credentials configured_unverified until real validation metadata exists.
            base_status = "configured_unverified"
        rotation = _rotation_metadata(
            provider,
            now=now,
            rotated_at_map=rotated_at_map,
            expires_at_map=expires_at_map,
            max_age_days=max_age_days,
        )
        status = _finalize_status(base_status, rotation)
        rows.append(
            _provider_row(
                provider=provider,
                category="ai",
                configured=configured,
                mode="not_applicable",
                status=status,
                components=components,
                last_successful_validation=None,
                last_validation_source="none",
                last_validation_failure=None,
                recent_failure_count=0,
                failure_classes=[],
                usage_evidence=_usage_evidence(
                    available=bucket["available"],
                    success_count=bucket["success"],
                    error_count=bucket["errors"],
                    error_classes=failure_classes,
                    note=LLM_TELEMETRY_NOTE,
                ),
                webhook_verification=_webhook_metadata(
                    status="not_applicable",
                    configured=False,
                    last_verified_at=None,
                ),
                rotation=rotation,
                invalid_rotation_metadata=_metadata_invalid_for(rotation_detail, provider),
                invalid_expiry_metadata=_metadata_invalid_for(expiry_detail, provider),
            )
        )
    return rows


def _oauth_rows(
    *,
    now: datetime,
    max_age_days: int,
    rotation_detail: Mapping[str, Any] | None = None,
    expiry_detail: Mapping[str, Any] | None = None,
    rotated_at_map: Mapping[str, datetime] | None = None,
    expires_at_map: Mapping[str, datetime] | None = None,
) -> list[dict[str, Any]]:
    rotation_detail, expiry_detail = _resolve_metadata_details(
        rotation_detail, expiry_detail, rotated_at_map, expires_at_map
    )
    configuration = settings.provider_oauth_configuration()
    status_map = {
        "configured": "configured_unverified",
        "not_configured": "missing",
        "incomplete_credentials": "incomplete",
        "missing_callback": "incomplete",
        "invalid_callback": "incomplete",
    }
    rotated_at_map = rotation_detail.get("values") or {}
    expires_at_map = expiry_detail.get("values") or {}
    rows: list[dict[str, Any]] = []
    for provider in OAUTH_PROVIDER_ORDER:
        info = configuration.get(provider) or {}
        state = str(info.get("status") or "unknown")
        components = _components(
            [
                ("client_credentials", bool(info.get("credentials_configured"))),
                ("callback_uri", bool(info.get("callback_configured"))),
                ("valid_callback_uri", bool(info.get("callback_valid"))),
            ]
        )
        configured = state == "configured"
        base_status = status_map.get(state, "unknown")
        rotation = _rotation_metadata(
            provider,
            now=now,
            rotated_at_map=rotated_at_map,
            expires_at_map=expires_at_map,
            max_age_days=max_age_days,
        )
        rows.append(
            _provider_row(
                provider=provider,
                category="oauth",
                configured=configured,
                mode="not_applicable",
                status=_finalize_status(base_status, rotation),
                components=components,
                last_successful_validation=None,
                last_validation_source="none",
                last_validation_failure=None,
                recent_failure_count=0,
                failure_classes=[],
                usage_evidence=_usage_evidence(note=NO_TELEMETRY_NOTE),
                webhook_verification=_webhook_metadata(
                    status="not_applicable",
                    configured=False,
                    last_verified_at=None,
                ),
                rotation=rotation,
                invalid_rotation_metadata=_metadata_invalid_for(rotation_detail, provider),
                invalid_expiry_metadata=_metadata_invalid_for(expiry_detail, provider),
            )
        )
    return rows


def _infra_rows(
    *,
    now: datetime,
    max_age_days: int,
    rotation_detail: Mapping[str, Any] | None = None,
    expiry_detail: Mapping[str, Any] | None = None,
    rotated_at_map: Mapping[str, datetime] | None = None,
    expires_at_map: Mapping[str, datetime] | None = None,
) -> list[dict[str, Any]]:
    rotation_detail, expiry_detail = _resolve_metadata_details(
        rotation_detail, expiry_detail, rotated_at_map, expires_at_map
    )
    database_configured = bool((settings.DATABASE_URL or "").strip())
    redis_url_present = bool((settings.REDIS_URL or "").strip())
    redis_cache_url_present = bool((settings.REDIS_CACHE_URL or "").strip())
    redis_configured = redis_url_present and redis_cache_url_present
    storage_access = bool((settings.MINIO_ACCESS_KEY or "").strip())
    storage_secret = bool((settings.MINIO_SECRET_KEY or "").strip())
    storage_bucket = bool((settings.MINIO_BUCKET or "").strip())
    storage_configured = storage_access and storage_secret and storage_bucket
    encryption_configured = bool((settings.API_KEY_ENCRYPTION_KEY or "").strip())

    definitions: list[
        tuple[str, bool, str, list[dict[str, Any]]]
    ] = [
        (
            "database",
            database_configured,
            "configured_unverified" if database_configured else "missing",
            _components([("database_url", database_configured)]),
        ),
    ]
    redis_components = _components(
        [
            ("redis_url", redis_url_present),
            ("redis_cache_url", redis_cache_url_present),
        ]
    )
    if redis_configured:
        redis_status = "configured_unverified"
    elif redis_url_present or redis_cache_url_present:
        redis_status = "incomplete"
    else:
        redis_status = "missing"
    definitions.append(("redis", redis_configured, redis_status, redis_components))

    storage_components = _components(
        [
            ("access_key", storage_access),
            ("secret_key", storage_secret),
            ("bucket", storage_bucket),
        ]
    )
    if storage_configured:
        storage_status = "configured_unverified"
    elif not storage_access and not storage_secret:
        storage_status = "missing"
    else:
        storage_status = "incomplete"
    definitions.append(
        ("storage", storage_configured, storage_status, storage_components)
    )

    definitions.append(
        (
            "api_key_encryption",
            encryption_configured,
            "configured_unverified" if encryption_configured else "missing",
            _components([("encryption_key", encryption_configured)]),
        )
    )

    rotated_at_map = rotation_detail.get("values") or {}
    expires_at_map = expiry_detail.get("values") or {}
    rows: list[dict[str, Any]] = []
    for provider, configured, base_status, components in definitions:
        rotation = _rotation_metadata(
            provider,
            now=now,
            rotated_at_map=rotated_at_map,
            expires_at_map=expires_at_map,
            max_age_days=max_age_days,
        )
        rows.append(
            _provider_row(
                provider=provider,
                category="infrastructure",
                configured=configured,
                mode="not_applicable",
                status=_finalize_status(base_status, rotation),
                components=components,
                last_successful_validation=None,
                last_validation_source="none",
                last_validation_failure=None,
                recent_failure_count=0,
                failure_classes=[],
                usage_evidence=_usage_evidence(note=NO_TELEMETRY_NOTE),
                webhook_verification=_webhook_metadata(
                    status="not_applicable",
                    configured=False,
                    last_verified_at=None,
                ),
                rotation=rotation,
                invalid_rotation_metadata=_metadata_invalid_for(rotation_detail, provider),
                invalid_expiry_metadata=_metadata_invalid_for(expiry_detail, provider),
            )
        )
    return rows


async def _byok_summary(
    db: AsyncSession,
    *,
    now: datetime,
    max_age_days: int,
) -> dict[str, Any]:
    """Aggregate BYOK key hygiene counts in SQL; never select key material or ids."""
    provider_expr = func.lower(func.trim(models.UserAPIKey.provider))
    provider_group = case(
        (provider_expr.in_(sorted(BYOK_PROVIDER_ALLOWLIST)), provider_expr),
        else_="other",
    )
    cutoff = now - timedelta(days=max_age_days)
    last_validated = models.UserAPIKey.last_validated
    created_at = models.UserAPIKey.created_at
    statement = (
        select(
            provider_group.label("provider_group"),
            func.count(models.UserAPIKey.id),
            func.count(func.distinct(models.UserAPIKey.user_id)),
            func.coalesce(
                func.sum(
                    case((last_validated.is_not(None), 1), else_=0)
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case((last_validated.is_(None), 1), else_=0)
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                created_at.is_not(None),
                                created_at <= cutoff,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                last_validated.is_not(None),
                                last_validated <= cutoff,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
        )
        .where(models.UserAPIKey.is_active.is_(True))
        .group_by(provider_group)
    )
    rows: list[dict[str, Any]] = []
    suppressed = 0
    for (
        provider_key,
        active_keys,
        user_count,
        validated_keys,
        never_validated_keys,
        rotation_due_keys,
        stale_keys,
    ) in (await db.execute(statement)).all():
        if int(user_count or 0) < MIN_COHORT_SIZE:
            suppressed += 1
            continue
        rows.append(
            {
                "provider": str(provider_key),
                "active_keys": int(active_keys or 0),
                "validated_keys": int(validated_keys or 0),
                "never_validated_keys": int(never_validated_keys or 0),
                "rotation_due_keys": int(rotation_due_keys or 0),
                "stale_keys": int(stale_keys or 0),
                "users": int(user_count or 0),
            }
        )
    rows.sort(
        key=lambda item: (-item["active_keys"], -item["users"], item["provider"])
    )
    return {
        "minimum_cohort_size": MIN_COHORT_SIZE,
        "rotation_max_age_days": max_age_days,
        "suppressed_provider_groups": suppressed,
        "providers": rows,
        "note": (
            "Aggregate BYOK key hygiene only. Key material, ciphertext, key names, "
            "per-key fingerprints and user identifiers are never selected or returned. "
            f"Provider groups with fewer than {MIN_COHORT_SIZE} distinct key-owning "
            "users are suppressed. rotation_due_keys counts active keys whose key was "
            "last set/replaced before the rotation window (user_api_keys.created_at, "
            "which is updated on replacement); stale_keys separately counts keys whose "
            "last validation is older than the window; never_validated_keys are "
            "reported separately."
        ),
    }


async def _provider_rows(
    db: AsyncSession,
    *,
    now: datetime,
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    max_age_days = int(settings.CREDENTIAL_ROTATION_MAX_AGE_DAYS)
    rotation_detail = _parse_provider_time_map_detail(settings.CREDENTIAL_ROTATED_AT)
    expiry_detail = _parse_provider_time_map_detail(settings.CREDENTIAL_EXPIRES_AT)
    rows: list[dict[str, Any]] = [
        await _billing_row(
            db,
            now=now,
            rotation_detail=rotation_detail,
            expiry_detail=expiry_detail,
            max_age_days=max_age_days,
        ),
        await _email_row(
            db,
            now=now,
            rotation_detail=rotation_detail,
            expiry_detail=expiry_detail,
            max_age_days=max_age_days,
        ),
        *await _ai_rows(
            db,
            now=now,
            rotation_detail=rotation_detail,
            expiry_detail=expiry_detail,
            max_age_days=max_age_days,
        ),
        *_oauth_rows(
            now=now,
            rotation_detail=rotation_detail,
            expiry_detail=expiry_detail,
            max_age_days=max_age_days,
        ),
        *_infra_rows(
            now=now,
            rotation_detail=rotation_detail,
            expiry_detail=expiry_detail,
            max_age_days=max_age_days,
        ),
    ]
    metadata = {
        "invalid_rotation_metadata": bool(rotation_detail["invalid"]),
        "invalid_expiry_metadata": bool(expiry_detail["invalid"]),
    }
    return rows, max_age_days, metadata


def _summary(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts = {
        "total_providers": len(rows),
        "configured": 0,
        "ok": 0,
        "configured_unverified": 0,
        "missing": 0,
        "incomplete": 0,
        "validation_failed": 0,
        "rotation_due": 0,
        "expired": 0,
        "unknown": 0,
    }
    for row in rows:
        if row["configured"]:
            counts["configured"] += 1
        status = row["status"]
        if status in counts:
            counts[status] += 1
    return counts


async def credential_health(
    db: AsyncSession,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return the read-only admin credential-health snapshot."""
    current = _utc(now)
    rows, max_age_days, metadata = await _provider_rows(db, now=current)
    byok = await _byok_summary(db, now=current, max_age_days=max_age_days)
    notes = [
        "Read-only metadata only. Secret values, prefixes, ciphertext, fingerprints, tokens and raw provider errors are never returned or logged.",
        "Rotation age and due dates come only from operator-maintained CREDENTIAL_ROTATED_AT and CREDENTIAL_EXPIRES_AT maps; without metadata key age and rotation status are unknown.",
        "Missing validation evidence is reported as configured_unverified, never as success.",
        "Evidence older than a provider's CREDENTIAL_ROTATED_AT entry is ignored. LLM call-attempt, webhook-handler and email-delivery telemetry are informational usage evidence only and never mark a credential verified or invalid; credential alerts are driven only by real validation or operator rotation/expiry metadata.",
        f"BYOK provider groups with fewer than {MIN_COHORT_SIZE} distinct key-owning users are suppressed.",
    ]
    if metadata["invalid_rotation_metadata"]:
        notes.append(
            "CREDENTIAL_ROTATED_AT contains malformed or unknown entries; invalid values are ignored and never echoed."
        )
    if metadata["invalid_expiry_metadata"]:
        notes.append(
            "CREDENTIAL_EXPIRES_AT contains malformed or unknown entries; invalid values are ignored and never echoed."
        )
    return {
        "generated_at": current.isoformat(),
        "aggregate_only": True,
        "minimum_cohort_size": MIN_COHORT_SIZE,
        "rotation_max_age_days": max_age_days,
        "invalid_rotation_metadata": metadata["invalid_rotation_metadata"],
        "invalid_expiry_metadata": metadata["invalid_expiry_metadata"],
        "summary": _summary(rows),
        "providers": rows,
        "byok": byok,
        "notes": notes,
    }


def _credential_row_missing(row: Mapping[str, Any] | None) -> bool:
    if row is None:
        return False
    return not bool(row.get("configured")) or bool(row.get("missing_components"))


async def credential_alert_signals(
    db: AsyncSession,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return durable alert signals for required, invalid or expired credentials.

    Missing-credential alerts are gated to deployment contexts where the
    credential is required (``BILLING_MODE=required``, enabled Resend email, or
    production platform OpenAI), so local/test suites do not open false alerts.
    Expired and rotation-due signals are built from rotation metadata independent
    of the single row status, and malformed rotation/expiry metadata opens an
    explicit metadata alert. Payloads contain only static allowlisted provider
    ids and bounded counts.
    """
    current = _utc(now)
    rows, max_age_days, metadata = await _provider_rows(db, now=current)
    by_provider = {row["provider"]: row for row in rows}

    missing_required: list[str] = []
    dodo = by_provider.get("dodo")
    if (
        settings.normalized_billing_mode == "required"
        and _credential_row_missing(dodo)
    ):
        missing_required.append("dodo")
    resend = by_provider.get("resend")
    email_provider = str(settings.EMAIL_PROVIDER or "").strip().lower()
    if (
        settings.EMAIL_ENABLED
        and email_provider == "resend"
        and _credential_row_missing(resend)
    ):
        missing_required.append("resend")
    openai = by_provider.get("openai")
    if (
        settings.is_production_like()
        and _credential_row_missing(openai)
    ):
        missing_required.append("openai")

    invalid_providers = [
        row["provider"] for row in rows if row["status"] == "validation_failed"
    ]
    expired_providers = [
        row["provider"] for row in rows if row["rotation"].get("expired")
    ]
    rotation_due_providers = [
        row["provider"]
        for row in rows
        if row["rotation"].get("rotation_due") and not row["rotation"].get("expired")
    ]
    invalid_rotation_providers = [
        row["provider"] for row in rows if row["invalid_rotation_metadata"]
    ]
    invalid_expiry_providers = [
        row["provider"] for row in rows if row["invalid_expiry_metadata"]
    ]

    signals: list[dict[str, Any]] = []
    if missing_required:
        ordered = sorted(missing_required)
        signals.append(
            {
                "kind": "credentials.missing",
                "severity": "critical",
                "owner": "Platform",
                "title": "Required credentials are missing or incomplete",
                "dedupe_key": "credentials.missing",
                "payload": {
                    "providers": ordered,
                    "count": len(ordered),
                    "statuses": {
                        provider: by_provider[provider]["status"]
                        for provider in ordered
                    },
                },
            }
        )
    if invalid_providers:
        ordered = sorted(invalid_providers)
        signals.append(
            {
                "kind": "credentials.invalid",
                "severity": "high",
                "owner": "Platform",
                "title": "Credential validation is failing",
                "dedupe_key": "credentials.invalid",
                "payload": {"providers": ordered, "count": len(ordered)},
            }
        )
    if expired_providers:
        ordered = sorted(expired_providers)
        signals.append(
            {
                "kind": "credentials.expired",
                "severity": "critical",
                "owner": "Platform",
                "title": "Credentials are expired",
                "dedupe_key": "credentials.expired",
                "payload": {"providers": ordered, "count": len(ordered)},
            }
        )
    if rotation_due_providers:
        ordered = sorted(rotation_due_providers)
        signals.append(
            {
                "kind": "credentials.rotation_due",
                "severity": "medium",
                "owner": "Platform",
                "title": "Credentials are due for rotation",
                "dedupe_key": "credentials.rotation_due",
                "payload": {
                    "providers": ordered,
                    "count": len(ordered),
                    "max_age_days": max_age_days,
                },
            }
        )
    if metadata["invalid_rotation_metadata"] or metadata["invalid_expiry_metadata"]:
        rotation_ordered = sorted(invalid_rotation_providers)
        expiry_ordered = sorted(invalid_expiry_providers)
        affected = sorted(set(rotation_ordered) | set(expiry_ordered))
        signals.append(
            {
                "kind": "credentials.metadata_invalid",
                "severity": "medium",
                "owner": "Platform",
                "title": "Credential rotation or expiry metadata is invalid",
                "dedupe_key": "credentials.metadata_invalid",
                "payload": {
                    "invalid_rotation_metadata": bool(
                        metadata["invalid_rotation_metadata"]
                    ),
                    "invalid_expiry_metadata": bool(metadata["invalid_expiry_metadata"]),
                    "providers": affected,
                    "count": len(affected),
                },
            }
        )
    return signals
