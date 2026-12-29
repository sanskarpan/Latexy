"""Read-only admin credential health metadata.

This service reports strictly allowlisted metadata about configured provider
credentials: presence booleans, mode, validation evidence timestamps, rotation
status and webhook verification state. Secret values, prefixes, ciphertext,
fingerprints, tokens, raw provider errors and user identifiers are never
selected, logged or returned.

Validation evidence comes only from durable first-party tables:

* ``billing_webhook_events`` for Dodo payment webhooks,
* ``email_delivery_events`` for signed Resend webhooks,
* ``llm_call_attempts`` for aggregate LLM provider attempt outcomes, and
* aggregate counts over ``user_api_keys`` metadata (never key material).

Rotation/expiry state comes only from operator-maintained allowlisted config
maps. Without operator metadata, key age and rotation status stay ``unknown``;
the service never infers an age from process start or the current clock alone.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..database import models

MIN_COHORT_SIZE = 5
MAX_EVIDENCE_COUNT = 100
LLM_FAILURE_WINDOW_DAYS = 30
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
    {"configured", "unconfigured", "verified", "failed", "not_applicable"}
)
ALLOWED_ROTATION_STATUSES = frozenset({"ok", "rotation_due", "expired", "unknown"})
ALLOWED_VALIDATION_SOURCES = frozenset(
    {
        "billing_webhook_event",
        "email_delivery_event",
        "llm_call_attempt",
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
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_provider_time_map(raw: Any) -> dict[str, datetime]:
    """Parse an allowlisted provider -> ISO timestamp map without logging values."""
    if isinstance(raw, str):
        text = raw.strip()
        if not text or len(text) > 20_000:
            return {}
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return {}
    elif isinstance(raw, Mapping):
        data = raw
    else:
        return {}
    if not isinstance(data, Mapping):
        return {}
    parsed: dict[str, datetime] = {}
    for key, value in data.items():
        if not isinstance(key, str):
            continue
        provider = key.strip().lower()
        if provider not in ALLOWED_PROVIDER_IDS:
            continue
        timestamp = _parse_timestamp(value)
        if timestamp is not None:
            parsed[provider] = timestamp
    return parsed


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
    expired = bool(expires_at is not None and expires_at <= now)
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
    age_seconds = (now - rotated_at).total_seconds()
    key_age_days = max(0, int(age_seconds // 86_400))
    due_at = rotated_at + timedelta(days=max_age_days)
    rotation_due = now >= due_at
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
    if base_status in {"missing", "incomplete", "unknown"}:
        return base_status
    if rotation.get("expired"):
        return "expired"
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
) -> dict[str, Any]:
    safe_mode = mode if mode in ALLOWED_MODES else "not_applicable"
    safe_status = status if status in ALLOWED_STATUSES else "unknown"
    safe_source = (
        last_validation_source
        if last_validation_source in ALLOWED_VALIDATION_SOURCES
        else "none"
    )
    safe_classes = [
        {"class": str(item["class"]), "count": int(item["count"])}
        for item in failure_classes
        if isinstance(item.get("class"), str)
    ]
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
        "webhook_verification": safe_webhook,
        "rotation": rotation,
    }


async def _billing_row(
    db: AsyncSession,
    *,
    now: datetime,
    rotated_at_map: Mapping[str, datetime],
    expires_at_map: Mapping[str, datetime],
    max_age_days: int,
) -> dict[str, Any]:
    success_at = (
        await db.execute(
            select(
                func.max(
                    func.coalesce(
                        models.BillingWebhookEvent.processed_at,
                        models.BillingWebhookEvent.received_at,
                    )
                )
            ).where(
                func.lower(func.trim(models.BillingWebhookEvent.provider)) == "dodo",
                models.BillingWebhookEvent.status == "processed",
            )
        )
    ).scalar()
    failure_count, failure_at = (
        await db.execute(
            select(
                func.count(models.BillingWebhookEvent.id),
                func.max(models.BillingWebhookEvent.received_at),
            ).where(
                func.lower(func.trim(models.BillingWebhookEvent.provider)) == "dodo",
                models.BillingWebhookEvent.status == "failed",
                models.BillingWebhookEvent.acknowledged_at.is_(None),
            )
        )
    ).one()
    failure_count = min(int(failure_count or 0), MAX_EVIDENCE_COUNT)
    last_success = _as_utc(success_at)
    last_failure = _as_utc(failure_at) if failure_count else None

    api_key_configured = bool((settings.dodo_api_key or "").strip())
    webhook_key_configured = bool((settings.dodo_webhook_key or "").strip())
    components = _components(
        [
            ("api_key", api_key_configured),
            ("webhook_key", webhook_key_configured),
        ]
    )
    configured = api_key_configured and webhook_key_configured
    mode = settings.normalized_dodo_mode if settings.normalized_dodo_mode in {"test", "live"} else "not_applicable"

    if not configured:
        base_status = "missing" if not any(item["configured"] for item in components) else "incomplete"
    else:
        validation_failed = failure_count > 0 and (
            last_success is None or (last_failure is not None and last_failure > last_success)
        )
        if validation_failed:
            base_status = "validation_failed"
        elif last_success is not None:
            base_status = "ok"
        else:
            base_status = "configured_unverified"

    rotation = _rotation_metadata(
        "dodo",
        now=now,
        rotated_at_map=rotated_at_map,
        expires_at_map=expires_at_map,
        max_age_days=max_age_days,
    )
    status = _finalize_status(base_status, rotation)

    if not webhook_key_configured:
        webhook_status = "unconfigured"
        webhook_last_verified = None
    elif failure_count > 0 and (
        last_success is None or (last_failure is not None and last_failure > last_success)
    ):
        webhook_status = "failed"
        webhook_last_verified = last_success
    elif last_success is not None:
        webhook_status = "verified"
        webhook_last_verified = last_success
    else:
        webhook_status = "configured"
        webhook_last_verified = None

    failure_classes = (
        [{"class": "webhook_failure", "count": failure_count}]
        if failure_count > 0
        else []
    )
    source = "billing_webhook_event" if last_success or last_failure else "none"
    return _provider_row(
        provider="dodo",
        category="billing",
        configured=configured,
        mode=mode,
        status=status,
        components=components,
        last_successful_validation=last_success,
        last_validation_source=source,
        last_validation_failure=last_failure,
        recent_failure_count=failure_count,
        failure_classes=failure_classes,
        webhook_verification=_webhook_metadata(
            status=webhook_status,
            configured=webhook_key_configured,
            last_verified_at=webhook_last_verified,
        ),
        rotation=rotation,
    )


async def _email_row(
    db: AsyncSession,
    *,
    now: datetime,
    rotated_at_map: Mapping[str, datetime],
    expires_at_map: Mapping[str, datetime],
    max_age_days: int,
) -> dict[str, Any]:
    provider_clause = func.lower(func.trim(models.EmailDeliveryEvent.provider)) == "resend"
    event_time = func.coalesce(
        models.EmailDeliveryEvent.occurred_at,
        models.EmailDeliveryEvent.received_at,
    )
    success_at = (
        await db.execute(
            select(func.max(event_time)).where(
                provider_clause,
                models.EmailDeliveryEvent.event_type.in_(EMAIL_SUCCESS_EVENT_TYPES),
            )
        )
    ).scalar()
    last_event_at = (
        await db.execute(
            select(func.max(event_time)).where(provider_clause)
        )
    ).scalar()
    failure_rows = (
        await db.execute(
            select(
                models.EmailDeliveryEvent.event_type,
                func.count(models.EmailDeliveryEvent.id),
                func.max(event_time),
            )
            .where(
                provider_clause,
                models.EmailDeliveryEvent.event_type.in_(EMAIL_FAILURE_EVENT_TYPES),
            )
            .group_by(models.EmailDeliveryEvent.event_type)
        )
    ).all()
    failure_classes: list[dict[str, Any]] = []
    failure_total = 0
    last_failure_at: datetime | None = None
    credential_failure_at: datetime | None = None
    for event_type, count, latest in failure_rows:
        bounded = min(int(count or 0), MAX_EVIDENCE_COUNT)
        failure_total += bounded
        failure_classes.append({"class": str(event_type), "count": bounded})
        latest_utc = _as_utc(latest)
        if latest_utc is not None and (
            last_failure_at is None or latest_utc > last_failure_at
        ):
            last_failure_at = latest_utc
        if str(event_type) == "email.failed":
            credential_failure_at = latest_utc
    failure_classes.sort(key=lambda item: (-item["count"], item["class"]))
    failure_total = min(failure_total, MAX_EVIDENCE_COUNT)

    last_success = _as_utc(success_at)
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

    validation_failed = credential_failure_at is not None and (
        last_success is None or credential_failure_at > last_success
    )
    if not api_key_configured:
        base_status = "incomplete" if webhook_secret_configured else "missing"
    elif not webhook_secret_configured:
        base_status = "incomplete"
    elif validation_failed:
        base_status = "validation_failed"
    elif last_success is not None:
        base_status = "ok"
    else:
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
    elif last_event is not None:
        webhook_status = "verified"
        webhook_last_verified = last_event
    else:
        webhook_status = "configured"
        webhook_last_verified = None

    source = "email_delivery_event" if last_success or last_failure_at else "none"
    return _provider_row(
        provider="resend",
        category="email",
        configured=configured,
        mode=mode,
        status=status,
        components=components,
        last_successful_validation=last_success,
        last_validation_source=source,
        last_validation_failure=last_failure_at,
        recent_failure_count=failure_total,
        failure_classes=failure_classes,
        webhook_verification=_webhook_metadata(
            status=webhook_status,
            configured=webhook_secret_configured,
            last_verified_at=webhook_last_verified,
        ),
        rotation=rotation,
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
    rotated_at_map: Mapping[str, datetime],
    expires_at_map: Mapping[str, datetime],
    max_age_days: int,
) -> list[dict[str, Any]]:
    provider_expr = func.lower(func.trim(models.LLMCallAttempt.provider))
    success_rows = (
        await db.execute(
            select(provider_expr, func.max(models.LLMCallAttempt.occurred_at))
            .where(
                provider_expr.in_(AI_PROVIDER_ORDER),
                models.LLMCallAttempt.status == "success",
            )
            .group_by(provider_expr)
        )
    ).all()
    success_by_provider = {
        str(provider): _as_utc(latest) for provider, latest in success_rows
    }
    failure_rows = (
        await db.execute(
            select(
                provider_expr,
                func.max(models.LLMCallAttempt.occurred_at),
            )
            .where(
                provider_expr.in_(AI_PROVIDER_ORDER),
                models.LLMCallAttempt.status != "success",
            )
            .group_by(provider_expr)
        )
    ).all()
    last_failure_by_provider = {
        str(provider): _as_utc(latest) for provider, latest in failure_rows
    }
    window_start = now - timedelta(days=LLM_FAILURE_WINDOW_DAYS)
    class_rows = (
        await db.execute(
            select(
                provider_expr,
                models.LLMCallAttempt.status,
                models.LLMCallAttempt.error_class,
                func.count(models.LLMCallAttempt.id),
            )
            .where(
                provider_expr.in_(AI_PROVIDER_ORDER),
                models.LLMCallAttempt.status != "success",
                models.LLMCallAttempt.occurred_at >= window_start,
            )
            .group_by(
                provider_expr,
                models.LLMCallAttempt.status,
                models.LLMCallAttempt.error_class,
            )
        )
    ).all()
    class_counts: dict[str, dict[str, int]] = {name: {} for name in AI_PROVIDER_ORDER}
    for provider, status, error_class, count in class_rows:
        provider_name = str(provider)
        if provider_name not in class_counts:
            continue
        failure_class = _llm_failure_class(status, error_class)
        class_counts[provider_name][failure_class] = min(
            MAX_EVIDENCE_COUNT,
            class_counts[provider_name].get(failure_class, 0) + int(count or 0),
        )

    rows: list[dict[str, Any]] = []
    for provider in AI_PROVIDER_ORDER:
        field_name = AI_PROVIDER_KEY_FIELDS[provider]
        key_value = getattr(settings, field_name, "")
        key_configured = bool(str(key_value or "").strip())
        components = _components([("api_key", key_configured)])
        configured = key_configured
        last_success = success_by_provider.get(provider)
        last_failure = last_failure_by_provider.get(provider)
        counts = class_counts.get(provider, {})
        failure_total = min(sum(counts.values()), MAX_EVIDENCE_COUNT)
        failure_classes = [
            {"class": name, "count": count}
            for name, count in sorted(
                (
                    (name, count)
                    for name, count in counts.items()
                    if name in ALLOWED_LLM_ERROR_CLASSES
                ),
                key=lambda item: (-item[1], item[0]),
            )
        ]
        validation_failed = configured and last_failure is not None and (
            last_success is None or last_failure > last_success
        )
        if not configured:
            base_status = "missing"
        elif validation_failed:
            base_status = "validation_failed"
        elif last_success is not None:
            base_status = "ok"
        else:
            base_status = "configured_unverified"
        rotation = _rotation_metadata(
            provider,
            now=now,
            rotated_at_map=rotated_at_map,
            expires_at_map=expires_at_map,
            max_age_days=max_age_days,
        )
        status = _finalize_status(base_status, rotation)
        source = "llm_call_attempt" if last_success or last_failure else "none"
        rows.append(
            _provider_row(
                provider=provider,
                category="ai",
                configured=configured,
                mode="not_applicable",
                status=status,
                components=components,
                last_successful_validation=last_success,
                last_validation_source=source,
                last_validation_failure=last_failure,
                recent_failure_count=failure_total,
                failure_classes=failure_classes,
                webhook_verification=_webhook_metadata(
                    status="not_applicable",
                    configured=False,
                    last_verified_at=None,
                ),
                rotation=rotation,
            )
        )
    return rows


def _oauth_rows(
    *,
    now: datetime,
    rotated_at_map: Mapping[str, datetime],
    expires_at_map: Mapping[str, datetime],
    max_age_days: int,
) -> list[dict[str, Any]]:
    configuration = settings.provider_oauth_configuration()
    status_map = {
        "configured": "ok",
        "not_configured": "missing",
        "incomplete_credentials": "incomplete",
        "missing_callback": "incomplete",
        "invalid_callback": "incomplete",
    }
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
                webhook_verification=_webhook_metadata(
                    status="not_applicable",
                    configured=False,
                    last_verified_at=None,
                ),
                rotation=rotation,
            )
        )
    return rows


def _infra_rows(
    *,
    now: datetime,
    rotated_at_map: Mapping[str, datetime],
    expires_at_map: Mapping[str, datetime],
    max_age_days: int,
) -> list[dict[str, Any]]:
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
            "ok" if database_configured else "missing",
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
        redis_status = "ok"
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
        storage_status = "ok"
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
            "ok" if encryption_configured else "missing",
            _components([("encryption_key", encryption_configured)]),
        )
    )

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
                webhook_verification=_webhook_metadata(
                    status="not_applicable",
                    configured=False,
                    last_verified_at=None,
                ),
                rotation=rotation,
            )
        )
    return rows


async def _byok_summary(
    db: AsyncSession,
    *,
    now: datetime,
    max_age_days: int,
) -> dict[str, Any]:
    """Aggregate BYOK key hygiene counts; never select key material or names."""
    statement = select(
        models.UserAPIKey.user_id,
        models.UserAPIKey.provider,
        models.UserAPIKey.is_active,
        models.UserAPIKey.last_validated,
        models.UserAPIKey.created_at,
    ).where(models.UserAPIKey.is_active.is_(True))
    buckets: dict[str, dict[str, Any]] = {}
    cutoff = now - timedelta(days=max_age_days)
    for user_id, provider, is_active, last_validated, created_at in (
        await db.execute(statement)
    ).all():
        if not user_id or not is_active:
            continue
        normalized_provider = str(provider or "").strip().lower()
        provider_key = (
            normalized_provider
            if normalized_provider in BYOK_PROVIDER_ALLOWLIST
            else "other"
        )
        bucket = buckets.setdefault(
            provider_key,
            {
                "users": set(),
                "active_keys": 0,
                "validated_keys": 0,
                "never_validated_keys": 0,
                "rotation_due_keys": 0,
                "stale_keys": 0,
            },
        )
        bucket["users"].add(str(user_id))
        bucket["active_keys"] += 1
        validated_at = _as_utc(last_validated)
        created = _as_utc(created_at)
        if validated_at is not None:
            bucket["validated_keys"] += 1
            if validated_at < cutoff:
                bucket["rotation_due_keys"] += 1
        else:
            bucket["never_validated_keys"] += 1
        reference = validated_at or created
        if reference is not None and reference < cutoff:
            bucket["stale_keys"] += 1

    rows: list[dict[str, Any]] = []
    suppressed = 0
    for provider_key in sorted(buckets):
        bucket = buckets[provider_key]
        if len(bucket["users"]) < MIN_COHORT_SIZE:
            suppressed += 1
            continue
        rows.append(
            {
                "provider": provider_key,
                "active_keys": bucket["active_keys"],
                "validated_keys": bucket["validated_keys"],
                "never_validated_keys": bucket["never_validated_keys"],
                "rotation_due_keys": bucket["rotation_due_keys"],
                "stale_keys": bucket["stale_keys"],
                "users": len(bucket["users"]),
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
            "users are suppressed."
        ),
    }


async def _provider_rows(
    db: AsyncSession,
    *,
    now: datetime,
) -> tuple[list[dict[str, Any]], int]:
    max_age_days = int(settings.CREDENTIAL_ROTATION_MAX_AGE_DAYS)
    rotated_at_map = _parse_provider_time_map(settings.CREDENTIAL_ROTATED_AT)
    expires_at_map = _parse_provider_time_map(settings.CREDENTIAL_EXPIRES_AT)
    rows: list[dict[str, Any]] = [
        await _billing_row(
            db,
            now=now,
            rotated_at_map=rotated_at_map,
            expires_at_map=expires_at_map,
            max_age_days=max_age_days,
        ),
        await _email_row(
            db,
            now=now,
            rotated_at_map=rotated_at_map,
            expires_at_map=expires_at_map,
            max_age_days=max_age_days,
        ),
        *await _ai_rows(
            db,
            now=now,
            rotated_at_map=rotated_at_map,
            expires_at_map=expires_at_map,
            max_age_days=max_age_days,
        ),
        *_oauth_rows(
            now=now,
            rotated_at_map=rotated_at_map,
            expires_at_map=expires_at_map,
            max_age_days=max_age_days,
        ),
        *_infra_rows(
            now=now,
            rotated_at_map=rotated_at_map,
            expires_at_map=expires_at_map,
            max_age_days=max_age_days,
        ),
    ]
    return rows, max_age_days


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
    rows, max_age_days = await _provider_rows(db, now=current)
    byok = await _byok_summary(db, now=current, max_age_days=max_age_days)
    return {
        "generated_at": current.isoformat(),
        "aggregate_only": True,
        "minimum_cohort_size": MIN_COHORT_SIZE,
        "rotation_max_age_days": max_age_days,
        "summary": _summary(rows),
        "providers": rows,
        "byok": byok,
        "notes": [
            "Read-only metadata only. Secret values, prefixes, ciphertext, fingerprints, tokens and raw provider errors are never returned or logged.",
            "Rotation age and due dates come only from operator-maintained CREDENTIAL_ROTATED_AT and CREDENTIAL_EXPIRES_AT maps; without metadata key age and rotation status are unknown.",
            "Missing validation evidence is reported as configured_unverified, never as success.",
            f"BYOK provider groups with fewer than {MIN_COHORT_SIZE} distinct key-owning users are suppressed.",
        ],
    }


async def credential_alert_signals(
    db: AsyncSession,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return durable alert signals for required, invalid or expired credentials.

    Missing-credential alerts are gated to deployment contexts where the
    credential is required (``BILLING_MODE=required``, enabled Resend email, or
    production platform OpenAI), so local/test suites do not open false alerts.
    Payloads contain only static allowlisted provider ids and bounded counts.
    """
    current = _utc(now)
    rows, max_age_days = await _provider_rows(db, now=current)
    by_provider = {row["provider"]: row for row in rows}

    missing_required: list[str] = []
    dodo = by_provider.get("dodo")
    if (
        settings.normalized_billing_mode == "required"
        and dodo is not None
        and dodo["status"] in {"missing", "incomplete"}
    ):
        missing_required.append("dodo")
    resend = by_provider.get("resend")
    email_provider = str(settings.EMAIL_PROVIDER or "").strip().lower()
    if (
        settings.EMAIL_ENABLED
        and email_provider == "resend"
        and resend is not None
        and resend["status"] in {"missing", "incomplete"}
    ):
        missing_required.append("resend")
    openai = by_provider.get("openai")
    if (
        settings.is_production_like()
        and openai is not None
        and openai["status"] in {"missing", "incomplete"}
    ):
        missing_required.append("openai")

    invalid_providers = [
        row["provider"] for row in rows if row["status"] == "validation_failed"
    ]
    expired_providers = [
        row["provider"] for row in rows if row["status"] == "expired"
    ]
    rotation_due_providers = [
        row["provider"] for row in rows if row["status"] == "rotation_due"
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
    return signals
