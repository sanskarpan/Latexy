"""Resend email delivery health, suppression and aggregate reporting.

The public webhook is verified with Resend's Svix signature scheme before any
payload is parsed. Ingested events are append-only and deduplicate on the signed
webhook id. A provider message id links an event back to the durable
``document_email_deliveries`` row that submitted it.

Privacy contract:
* no recipient address, subject, body, header or raw provider payload is stored;
* only a one-way recipient digest is kept, for local suppression checks;
* the admin response contains aggregates and bounded operational labels only;
* rates are withheld below five observed outcomes so a tiny sample cannot
  identify an individual worker action.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional
from uuid import uuid4

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..database.models import (
    DocumentEmailDelivery,
    EmailDeliveryEvent,
    EmailOutboundMessage,
    EmailRecipientSuppression,
)
from .email_privacy import recipient_digest

PROVIDER = "resend"
SIGNATURE_TOLERANCE_SECONDS = 300
MIN_RATE_SAMPLE = 5
COMPLAINT_REVIEW_PCT = 0.1
BOUNCE_REVIEW_PCT = 2.0
DELAY_REVIEW_PCT = 1.0
DELIVERY_TARGET_PCT = 98.0
ALERT_WINDOW_DAYS = 7
ALERT_BOUNCE_PCT = 2.0
ALERT_COMPLAINT_PCT = 0.1
ALERT_DELAY_PCT = 1.0
MAX_RECENT_FAILURES = 20

KNOWN_EVENT_TYPES = frozenset(
    {
        "email.sent",
        "email.delivered",
        "email.delivery_delayed",
        "email.bounced",
        "email.complained",
        "email.failed",
        "email.suppressed",
        "suppression.added",
        "suppression.removed",
    }
)
FAILURE_EVENT_TYPES = (
    "email.bounced",
    "email.complained",
    "email.delivery_delayed",
    "email.failed",
    "email.suppressed",
)
# Delivery outcomes that can be attached to one outbound message id. Suppression
# events are recipient-scoped and must not count as unmatched messages.
RECONCILABLE_EVENT_TYPES = (
    "email.sent",
    "email.delivered",
    "email.bounced",
    "email.complained",
    "email.delivery_delayed",
    "email.failed",
    "email.suppressed",
)



class EmailWebhookError(ValueError):
    """A webhook that cannot be authenticated or safely normalized."""


def _normalized_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    return {str(key).lower(): str(value) for key, value in (headers or {}).items()}


def _first_header(headers: dict[str, str], *names: str) -> str:
    for name in names:
        value = headers.get(name)
        if value:
            return value
    return ""


def verify_resend_signature(
    payload: bytes,
    headers: Mapping[str, str] | None,
    secret: str | None = None,
) -> bool:
    """Verify a Resend/Svix webhook signature against the raw body.

    Resend documents the Svix ``svix-*`` headers. Standard-webhook ``webhook-*``
    aliases are accepted for provider-compatible relays. A missing secret always
    fails closed.
    """
    signing_secret = secret if secret is not None else settings.RESEND_WEBHOOK_SECRET
    normalized = _normalized_headers(headers)
    webhook_id = _first_header(normalized, "svix-id", "webhook-id")
    timestamp = _first_header(normalized, "svix-timestamp", "webhook-timestamp")
    signatures = _first_header(normalized, "svix-signature", "webhook-signature")
    if not signing_secret or not webhook_id or not timestamp or not signatures:
        return False
    try:
        signed_at = int(timestamp)
        if abs(time.time() - signed_at) > SIGNATURE_TOLERANCE_SECONDS:
            return False
        key_text = signing_secret.removeprefix("whsec_")
        candidate_keys: list[bytes] = []
        try:
            candidate_keys.append(
                base64.b64decode(key_text + "=" * (-len(key_text) % 4), validate=True)
            )
        except ValueError:
            pass
        # Also accept a raw operator secret for relays that do not use Svix's
        # base64-encoded secret format.
        raw_key = key_text.encode("utf-8")
        if raw_key not in candidate_keys:
            candidate_keys.append(raw_key)
        message = webhook_id.encode() + b"." + timestamp.encode() + b"." + payload
        for signing_key in candidate_keys:
            expected = base64.b64encode(
                hmac.new(signing_key, message, hashlib.sha256).digest()
            ).decode()
            if any(
                hmac.compare_digest(candidate.split(",", 1)[-1], expected)
                for candidate in signatures.split()
                if candidate.startswith("v1,")
            ):
                return True
        return False
    except (ValueError, TypeError):
        return False


def _safe_text(value: Any, limit: int) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    cleaned = "".join(
        char for char in text if char.isprintable() and char not in "\r\n\t"
    )
    return cleaned[:limit] or None


_SAFE_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]*")


def _safe_label(value: Any, limit: int) -> Optional[str]:
    """Keep only short operational labels; never free-form diagnostics."""
    text = _safe_text(value, limit)
    if text is None or _SAFE_LABEL_RE.fullmatch(text) is None:
        return None
    return text[:limit]


def _parse_time(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _recipient_from_data(data: Mapping[str, Any]) -> Optional[str]:
    recipients = data.get("to")
    if isinstance(recipients, (list, tuple)):
        for candidate in recipients:
            if isinstance(candidate, str) and candidate.strip():
                return candidate
    email = data.get("email")
    return email if isinstance(email, str) else None


def _normalize_bounce_type(data: Mapping[str, Any]) -> Optional[str]:
    bounce = data.get("bounce")
    if not isinstance(bounce, Mapping):
        return None
    raw = _safe_text(bounce.get("type"), 32)
    if not raw:
        return None
    lowered = raw.lower()
    if lowered in {"permanent", "hard"}:
        return "permanent"
    if lowered in {"temporary", "transient", "soft"}:
        return "transient"
    if lowered == "undetermined":
        return "undetermined"
    return "unknown"


def _normalize_bounce_subtype(data: Mapping[str, Any]) -> Optional[str]:
    bounce = data.get("bounce")
    if not isinstance(bounce, Mapping):
        return None
    return _safe_label(bounce.get("subType") or bounce.get("subtype"), 64)


def _event_kind(raw_type: Any) -> str:
    event_type = _safe_text(raw_type, 64)
    if event_type in KNOWN_EVENT_TYPES:
        return event_type
    return "unknown"


def _is_retryable(event_type: str, bounce_type: str | None) -> bool:
    """Only temporary provider conditions are retryable.

    Hard bounces, complaints, suppressions, invalid payloads and permanent
    provider failures must never be retried. A delayed delivery or a temporary
    bounce is safe to classify as transient.
    """
    return event_type == "email.delivery_delayed" or (
        event_type == "email.bounced" and bounce_type == "transient"
    )


async def _mapped_delivery(
    db: AsyncSession, provider_message_id: str | None
) -> DocumentEmailDelivery | None:
    if not provider_message_id:
        return None
    result = await db.execute(
        select(DocumentEmailDelivery)
        .where(DocumentEmailDelivery.provider_message_id == provider_message_id)
        .order_by(DocumentEmailDelivery.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


def _suppression_reason(event_type: str, bounce_type: str | None, data: Mapping[str, Any]) -> str | None:
    if event_type == "email.complained":
        return "complaint"
    if event_type == "email.bounced" and bounce_type != "transient":
        return "bounce"
    if event_type == "email.suppressed":
        return "provider"
    if event_type == "suppression.added":
        origin = _safe_text(data.get("origin"), 32)
        if origin in {"bounce", "complaint", "manual"}:
            return origin
        return "provider"
    return None


async def _upsert_suppression(
    db: AsyncSession,
    *,
    recipient_hash: str,
    reason: str,
    source_event_id: str,
    delivery_id: str | None,
) -> None:
    now = datetime.now(timezone.utc)
    statement = (
        pg_insert(EmailRecipientSuppression)
        .values(
            id=str(uuid4()),
            provider=PROVIDER,
            recipient_hash=recipient_hash,
            reason=reason,
            source_event_id=source_event_id,
            delivery_id=delivery_id,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_update(
            constraint="uq_email_recipient_suppressions_provider_hash",
            set_={
                "reason": reason,
                "source_event_id": source_event_id,
                "delivery_id": delivery_id,
                "updated_at": now,
            },
        )
    )
    await db.execute(statement)


async def ingest_resend_event(
    db: AsyncSession,
    payload: bytes,
    headers: Mapping[str, str] | None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify, deduplicate and persist one signed Resend webhook event."""
    if not settings.RESEND_WEBHOOK_SECRET:
        raise EmailWebhookError("webhook_verification_unconfigured")
    if not verify_resend_signature(payload, headers):
        raise EmailWebhookError("invalid_signature")

    normalized_headers = _normalized_headers(headers)
    provider_event_id = _safe_text(
        _first_header(normalized_headers, "svix-id", "webhook-id"), 255
    )
    if not provider_event_id:
        raise EmailWebhookError("missing_event_id")

    existing = await db.execute(
        select(EmailDeliveryEvent.id).where(
            EmailDeliveryEvent.provider == PROVIDER,
            EmailDeliveryEvent.provider_event_id == provider_event_id,
        )
    )
    if existing.scalar_one_or_none() is not None:
        return {"status": "duplicate", "event_type": None}

    import json

    try:
        envelope = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise EmailWebhookError("invalid_json") from exc
    if not isinstance(envelope, dict):
        raise EmailWebhookError("invalid_envelope")

    data = envelope.get("data")
    if not isinstance(data, dict):
        data = {}
    event_type = _event_kind(envelope.get("type"))
    provider_message_id = _safe_text(
        data.get("email_id") or data.get("source_id"), 255
    )
    bounce_type = _normalize_bounce_type(data)
    bounce_subtype = _normalize_bounce_subtype(data)
    recipient_hash = recipient_digest(_recipient_from_data(data))
    occurred_at = (
        _parse_time(envelope.get("created_at"))
        or _parse_time(data.get("created_at"))
        or now
        or datetime.now(timezone.utc)
    )
    delivery = await _mapped_delivery(db, provider_message_id)

    event = EmailDeliveryEvent(
        id=str(uuid4()),
        provider=PROVIDER,
        provider_event_id=provider_event_id,
        event_type=event_type,
        provider_message_id=provider_message_id,
        delivery_id=str(delivery.id) if delivery is not None else None,
        recipient_hash=recipient_hash,
        bounce_type=bounce_type,
        bounce_subtype=bounce_subtype,
        retryable=_is_retryable(event_type, bounce_type),
        occurred_at=occurred_at,
        received_at=now or datetime.now(timezone.utc),
    )
    db.add(event)
    try:
        await db.flush()
    except IntegrityError:
        # The unique (provider, event id) constraint is the final idempotency
        # fence if another delivery won the race between our read and insert.
        await db.rollback()
        return {"status": "duplicate", "event_type": None}

    # Mirror the provider outcome into the operator-facing outbound ledger.
    # A message submitted outside the backend (for example Better Auth
    # verification/reset mail sent by the frontend) is imported here on its
    # first event, so the ledger can no longer report zero while Resend reports
    # real traffic.
    from .email_ledger_service import provider_tags, reconcile_provider_event

    await reconcile_provider_event(
        db,
        event_type=event_type,
        provider_message_id=provider_message_id,
        recipient_hash=recipient_hash,
        bounce_type=bounce_type,
        occurred_at=occurred_at,
        tags=provider_tags(data),
        now=now,
    )

    suppression_reason = _suppression_reason(event_type, bounce_type, data)
    if recipient_hash and event_type == "suppression.removed":
        await db.execute(
            delete(EmailRecipientSuppression).where(
                EmailRecipientSuppression.provider == PROVIDER,
                EmailRecipientSuppression.recipient_hash == recipient_hash,
            )
        )
    elif recipient_hash and suppression_reason:
        await _upsert_suppression(
            db,
            recipient_hash=recipient_hash,
            reason=suppression_reason,
            source_event_id=provider_event_id,
            delivery_id=str(delivery.id) if delivery is not None else None,
        )

    await db.commit()
    return {
        "status": "ignored" if event_type == "unknown" else "processed",
        "event_type": event_type,
        "delivery_mapped": delivery is not None,
    }


async def is_recipient_suppressed(
    db: AsyncSession, email: str | None, *, provider: str = PROVIDER
) -> bool:
    digest = recipient_digest(email)
    if not digest:
        return False
    result = await db.execute(
        select(EmailRecipientSuppression.id).where(
            EmailRecipientSuppression.provider == provider,
            EmailRecipientSuppression.recipient_hash == digest,
        )
    )
    return result.scalar_one_or_none() is not None


def _rate(numerator: int, denominator: int) -> Optional[float]:
    if denominator < MIN_RATE_SAMPLE or denominator <= 0:
        return None
    return round(numerator / denominator * 100.0, 2)


async def email_health(
    db: AsyncSession,
    *,
    days: int = 30,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return aggregate delivery health, recent failures and suppression state."""
    current = now or datetime.now(timezone.utc)
    from .analytics_definitions import utc_day_window

    _start_day, _end_day, start, end, days = utc_day_window(
        days, now=current
    )
    event_at = func.coalesce(EmailDeliveryEvent.occurred_at, EmailDeliveryEvent.received_at)

    event_rows = (
        await db.execute(
            select(EmailDeliveryEvent.event_type, func.count(EmailDeliveryEvent.id))
            .where(event_at >= start)
            .group_by(EmailDeliveryEvent.event_type)
        )
    ).all()
    event_counts = {str(row[0]): int(row[1]) for row in event_rows}

    ledger_rows = (
        await db.execute(
            select(
                EmailOutboundMessage.status,
                EmailOutboundMessage.source,
                EmailOutboundMessage.stream,
                func.count(EmailOutboundMessage.id),
            )
            .where(EmailOutboundMessage.created_at >= start)
            .group_by(
                EmailOutboundMessage.status,
                EmailOutboundMessage.source,
                EmailOutboundMessage.stream,
            )
        )
    ).all()
    ledger_counts: dict[str, int] = {}
    ledger_local = 0
    ledger_provider = 0
    stream_counts: dict[str, dict[str, int]] = {}
    for status, source, stream, count in ledger_rows:
        ledger_counts[str(status)] = ledger_counts.get(str(status), 0) + int(count)
        if str(source) == "provider":
            ledger_provider += int(count)
        else:
            ledger_local += int(count)
        stream_key = str(stream or "unknown")
        bucket = stream_counts.setdefault(stream_key, {})
        bucket[str(status)] = bucket.get(str(status), 0) + int(count)

    # Document deliveries recorded before this ledger existed (and any row
    # created while the ledger write was unavailable) still count once.
    ledger_key_subquery = select(EmailOutboundMessage.idempotency_key).where(
        EmailOutboundMessage.idempotency_key.is_not(None)
    )
    doc_fallback_rows = (
        await db.execute(
            select(DocumentEmailDelivery.status, func.count(DocumentEmailDelivery.id))
            .where(
                DocumentEmailDelivery.created_at >= start,
                DocumentEmailDelivery.idempotency_key.notin_(ledger_key_subquery),
            )
            .group_by(DocumentEmailDelivery.status)
        )
    ).all()
    doc_fallback_counts = {str(row[0]): int(row[1]) for row in doc_fallback_rows}

    delayed_with_message = int(
        (
            await db.execute(
                select(
                    func.count(func.distinct(EmailDeliveryEvent.provider_message_id))
                ).where(
                    event_at >= start,
                    EmailDeliveryEvent.event_type == "email.delivery_delayed",
                    EmailDeliveryEvent.provider_message_id.is_not(None),
                )
            )
        ).scalar_one()
        or 0
    )
    delayed_without_message = int(
        (
            await db.execute(
                select(func.count(EmailDeliveryEvent.id)).where(
                    event_at >= start,
                    EmailDeliveryEvent.event_type == "email.delivery_delayed",
                    EmailDeliveryEvent.provider_message_id.is_(None),
                )
            )
        ).scalar_one()
        or 0
    )
    delayed_messages = delayed_with_message + delayed_without_message

    provider_messages = int(
        (
            await db.execute(
                select(
                    func.count(func.distinct(EmailDeliveryEvent.provider_message_id))
                ).where(
                    event_at >= start,
                    EmailDeliveryEvent.provider_message_id.is_not(None),
                    EmailDeliveryEvent.event_type.in_(RECONCILABLE_EVENT_TYPES),
                )
            )
        ).scalar_one()
        or 0
    )
    ledger_message_subquery = select(EmailOutboundMessage.provider_message_id).where(
        EmailOutboundMessage.provider_message_id.is_not(None)
    )
    local_message_subquery = select(EmailOutboundMessage.provider_message_id).where(
        EmailOutboundMessage.provider_message_id.is_not(None),
        EmailOutboundMessage.source == "local",
    )
    document_message_subquery = select(DocumentEmailDelivery.provider_message_id).where(
        DocumentEmailDelivery.provider_message_id.is_not(None)
    )
    matched_provider_messages = int(
        (
            await db.execute(
                select(
                    func.count(func.distinct(EmailDeliveryEvent.provider_message_id))
                ).where(
                    event_at >= start,
                    EmailDeliveryEvent.provider_message_id.is_not(None),
                    EmailDeliveryEvent.event_type.in_(RECONCILABLE_EVENT_TYPES),
                    or_(
                        EmailDeliveryEvent.provider_message_id.in_(
                            ledger_message_subquery
                        ),
                        EmailDeliveryEvent.provider_message_id.in_(
                            document_message_subquery
                        ),
                    ),
                )
            )
        ).scalar_one()
        or 0
    )
    matched_local_messages = int(
        (
            await db.execute(
                select(
                    func.count(func.distinct(EmailDeliveryEvent.provider_message_id))
                ).where(
                    event_at >= start,
                    EmailDeliveryEvent.provider_message_id.is_not(None),
                    EmailDeliveryEvent.event_type.in_(RECONCILABLE_EVENT_TYPES),
                    or_(
                        EmailDeliveryEvent.provider_message_id.in_(
                            local_message_subquery
                        ),
                        EmailDeliveryEvent.provider_message_id.in_(
                            document_message_subquery
                        ),
                    ),
                )
            )
        ).scalar_one()
        or 0
    )
    unmatched_provider_messages = max(provider_messages - matched_provider_messages, 0)

    active_suppressions = int(
        (
            await db.execute(
                select(func.count(EmailRecipientSuppression.id))
            )
        ).scalar_one()
        or 0
    )
    added_in_period = int(
        (
            await db.execute(
                select(func.count(EmailRecipientSuppression.id)).where(
                    EmailRecipientSuppression.created_at >= start
                )
            )
        ).scalar_one()
        or 0
    )
    removed_in_period = int(
        (
            await db.execute(
                select(func.count(EmailDeliveryEvent.id)).where(
                    EmailDeliveryEvent.event_type == "suppression.removed",
                    event_at >= start,
                )
            )
        ).scalar_one()
        or 0
    )

    recent_rows = (
        await db.execute(
            select(
                EmailDeliveryEvent,
                DocumentEmailDelivery.status.label("delivery_status"),
            )
            .outerjoin(
                DocumentEmailDelivery,
                DocumentEmailDelivery.id == EmailDeliveryEvent.delivery_id,
            )
            .where(
                event_at >= start,
                EmailDeliveryEvent.event_type.in_(FAILURE_EVENT_TYPES),
            )
            .order_by(event_at.desc())
            .limit(MAX_RECENT_FAILURES)
        )
    ).all()
    recent_failures = []
    for event, delivery_status in recent_rows:
        recent_failures.append(
            {
                "event_type": event.event_type,
                "occurred_at": (
                    event.occurred_at.isoformat()
                    if event.occurred_at
                    else event.received_at.isoformat()
                ),
                "bounce_type": event.bounce_type,
                "bounce_subtype": event.bounce_subtype,
                "retryable": bool(event.retryable),
                "delivery_mapped": event.delivery_id is not None,
                "delivery_status": delivery_status,
            }
        )

    delivered = event_counts.get("email.delivered", 0)
    bounced = event_counts.get("email.bounced", 0)
    complained = event_counts.get("email.complained", 0)
    delayed = event_counts.get("email.delivery_delayed", 0)
    attempted = delivered + bounced + complained
    rates_withheld = attempted < MIN_RATE_SAMPLE
    bounce_rate = None if rates_withheld else _rate(bounced, attempted)
    complaint_rate = None if rates_withheld else _rate(complained, attempted)
    delivery_rate = None if rates_withheld else _rate(delivered, attempted)
    # Delayed messages are still in flight and may outnumber settled
    # delivered/bounced/complaint outcomes. Bound the denominator so the rate
    # cannot exceed 100% while still exposing a large delay backlog.
    delay_rate = (
        None
        if rates_withheld
        else _rate(delayed_messages, max(attempted, delayed_messages))
    )

    outbound_accepted = sum(
        ledger_counts.get(status, 0)
        for status in ("accepted", "delivered", "delayed", "bounced", "complained")
    ) + doc_fallback_counts.get("accepted", 0)
    outbound_failed = sum(
        ledger_counts.get(status, 0)
        for status in ("failed", "rejected", "suppressed")
    ) + doc_fallback_counts.get("failed", 0)
    outbound_pending = ledger_counts.get("queued", 0) + doc_fallback_counts.get(
        "pending", 0
    ) + doc_fallback_counts.get("processing", 0)
    outbound_total = sum(ledger_counts.values()) + sum(doc_fallback_counts.values())

    ledger_outcomes = {
        status: ledger_counts.get(status, 0)
        for status in (
            "queued",
            "accepted",
            "delayed",
            "delivered",
            "bounced",
            "complained",
            "failed",
            "rejected",
            "suppressed",
        )
    }
    by_stream: dict[str, dict[str, int]] = {}
    for stream_key in ("transactional", "marketing", "unknown"):
        counts = stream_counts.get(stream_key, {})
        by_stream[stream_key] = {
            "outbound": sum(counts.values()),
            "delivered": counts.get("delivered", 0),
            "bounced": counts.get("bounced", 0),
            "complained": counts.get("complained", 0),
            "delayed": counts.get("delayed", 0),
            "failed": sum(
                counts.get(status, 0)
                for status in ("failed", "rejected", "suppressed")
            ),
            "pending": counts.get("queued", 0),
        }
    provider_outcomes = {
        "delivered": delivered,
        "bounced": bounced,
        "complained": complained,
        "delayed": delayed_messages,
        "failed": event_counts.get("email.failed", 0),
        "suppressed": event_counts.get("email.suppressed", 0),
    }
    parity_pct = (
        round(matched_provider_messages / provider_messages * 100.0, 2)
        if provider_messages
        else None
    )
    local_coverage_pct = (
        round(matched_local_messages / provider_messages * 100.0, 2)
        if provider_messages
        else None
    )

    signature_configured = bool(settings.RESEND_WEBHOOK_SECRET)
    if not signature_configured:
        health_status = "unconfigured"
    elif (
        complaint_rate is not None and complaint_rate >= COMPLAINT_REVIEW_PCT
    ) or (bounce_rate is not None and bounce_rate >= BOUNCE_REVIEW_PCT) or (
        delay_rate is not None and delay_rate >= DELAY_REVIEW_PCT
    ):
        health_status = "review"
    elif (
        bounced
        or complained
        or delayed
        or event_counts.get("email.failed", 0)
        or ledger_counts.get("rejected", 0)
    ):
        health_status = "watch"
    else:
        health_status = "ok"

    suppression_status = "unconfigured" if not signature_configured else health_status
    notes = [
        "Recipient addresses are never stored or returned; suppression uses a one-way digest.",
        "Rates are withheld until at least five delivered/bounced/complaint outcomes exist.",
        "Hard bounces, complaints and provider suppressions block future document emails.",
        "Temporary bounces and delivery delays are retryable; permanent failures are not.",
        "The outbound ledger records local submissions and imports provider-only messages so counts can be reconciled to signed Resend events.",
        "Live domain/DKIM/SPF verification and delivered-rate targets still require production evidence; this view only proves ingestion and reconciliation.",
    ]

    return {
        "provider": PROVIDER,
        "configured_provider": str(settings.EMAIL_PROVIDER or "unknown"),
        "period": {
            "days": days,
            "start": start.isoformat(),
            "end": end.isoformat(),
        },
        "minimum_rate_sample": MIN_RATE_SAMPLE,
        "delivery_target_pct": DELIVERY_TARGET_PCT,
        "alert_thresholds": {
            "window_days": ALERT_WINDOW_DAYS,
            "bounce_rate_pct": ALERT_BOUNCE_PCT,
            "complaint_rate_pct": ALERT_COMPLAINT_PCT,
            "delay_rate_pct": ALERT_DELAY_PCT,
        },
        "signature_verification": {
            "configured": signature_configured,
            "scheme": "svix",
            "tolerance_seconds": SIGNATURE_TOLERANCE_SECONDS,
        },
        "summary": {
            "outbound": {
                "total": outbound_total,
                "accepted": outbound_accepted,
                "failed": outbound_failed,
                "pending": outbound_pending,
            },
            "events": {
                "sent": event_counts.get("email.sent", 0),
                "delivered": delivered,
                "bounced": bounced,
                "complained": complained,
                "delayed": delayed,
                "delayed_messages": delayed_messages,
                "failed": event_counts.get("email.failed", 0),
                "suppressed": event_counts.get("email.suppressed", 0),
                "suppression_added": event_counts.get("suppression.added", 0),
                "suppression_removed": event_counts.get("suppression.removed", 0),
                "unknown": event_counts.get("unknown", 0),
            },
            "attempted": attempted,
            "bounce_rate_pct": bounce_rate,
            "complaint_rate_pct": complaint_rate,
            "delivery_rate_pct": delivery_rate,
            "delay_rate_pct": delay_rate,
            # Stable aliases for dashboards that already use the shorter names.
            "bounce_rate": bounce_rate,
            "complaint_rate": complaint_rate,
            "delivery_rate": delivery_rate,
            "delay_rate": delay_rate,
            "rates_withheld": rates_withheld,
            "sample_size": attempted,
        },
        "ledger": {
            "recorded": outbound_total,
            "local_recorded": ledger_local + sum(doc_fallback_counts.values()),
            "provider_reconciled": ledger_provider,
            "outcomes": ledger_outcomes,
            "provider_outcomes": provider_outcomes,
            "provider_messages": provider_messages,
            "matched_provider_messages": matched_provider_messages,
            "unmatched_provider_messages": unmatched_provider_messages,
            "match_rate_pct": parity_pct,
            "local_coverage_pct": local_coverage_pct,
            "parity_ok": (
                None if provider_messages == 0 else unmatched_provider_messages == 0
            ),
        },
        # Explicit stream separation: marketing/lifecycle mail is configured on
        # its own key/from-domain and must never be mixed into transactional
        # reputation decisions.
        "streams": by_stream,
        "event_types": [
            {"event_type": event_type, "count": count}
            for event_type, count in sorted(
                event_counts.items(), key=lambda item: (-item[1], item[0])
            )
        ],
        "recent_failures": recent_failures,
        "suppression": {
            "status": suppression_status,
            "active_recipients": active_suppressions,
            "added_in_period": added_in_period,
            "removed_in_period": removed_in_period,
            "provider_side_suppression": True,
            "local_enforcement": True,
            "review_thresholds": {
                "complaint_rate_pct": COMPLAINT_REVIEW_PCT,
                "bounce_rate_pct": BOUNCE_REVIEW_PCT,
                "delay_rate_pct": DELAY_REVIEW_PCT,
            },
            "policy": (
                "Resend suppresses hard bounces and complaints on its side. "
                "Latexy also stores a one-way digest locally and refuses new "
                "document emails to suppressed recipients."
            ),
        },
        "notes": notes,
        "generated_at": current.isoformat(),
    }


def _transactional_event_clause():
    """Exclude messages explicitly tagged as marketing from reputation alerts.

    Rows imported from signed provider events inherit the bounded ``stream``
    tag from Resend, so marketing/lifecycle traffic on a shared webhook cannot
    inflate the transactional bounce/complaint/delay alerts. Events without a
    message id or a known stream stay in the transactional bucket: an unknown
    message is safer to count than to hide.
    """
    marketing_message_ids = select(EmailOutboundMessage.provider_message_id).where(
        EmailOutboundMessage.provider == PROVIDER,
        EmailOutboundMessage.stream == "marketing",
        EmailOutboundMessage.provider_message_id.is_not(None),
    )
    return or_(
        EmailDeliveryEvent.provider_message_id.is_(None),
        EmailDeliveryEvent.provider_message_id.notin_(marketing_message_ids),
    )


async def email_alert_signals(
    db: AsyncSession,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return durable-alert signals for the transactional email stream.

    Thresholds match the issue's reputation guardrails: bounce rate at or above
    2%, complaint rate at or above 0.1%, and delayed messages at or above 1% of
    the attempted sample. Marketing-tagged messages are excluded. The payload
    is aggregate-only and contains no recipient data.
    """
    end = now or datetime.now(timezone.utc)
    start = end - timedelta(days=ALERT_WINDOW_DAYS)
    event_at = func.coalesce(
        EmailDeliveryEvent.occurred_at, EmailDeliveryEvent.received_at
    )
    transactional_events = _transactional_event_clause()
    rows = (
        await db.execute(
            select(EmailDeliveryEvent.event_type, func.count(EmailDeliveryEvent.id))
            .where(event_at >= start, transactional_events)
            .group_by(EmailDeliveryEvent.event_type)
        )
    ).all()
    counts = {str(row[0]): int(row[1]) for row in rows}
    delivered = counts.get("email.delivered", 0)
    bounced = counts.get("email.bounced", 0)
    complained = counts.get("email.complained", 0)
    attempted = delivered + bounced + complained
    if attempted < MIN_RATE_SAMPLE:
        return []

    delayed_with_message = int(
        (
            await db.execute(
                select(
                    func.count(func.distinct(EmailDeliveryEvent.provider_message_id))
                ).where(
                    event_at >= start,
                    EmailDeliveryEvent.event_type == "email.delivery_delayed",
                    EmailDeliveryEvent.provider_message_id.is_not(None),
                    transactional_events,
                )
            )
        ).scalar_one()
        or 0
    )
    delayed_without_message = int(
        (
            await db.execute(
                select(func.count(EmailDeliveryEvent.id)).where(
                    event_at >= start,
                    EmailDeliveryEvent.event_type == "email.delivery_delayed",
                    EmailDeliveryEvent.provider_message_id.is_(None),
                )
            )
        ).scalar_one()
        or 0
    )
    delayed_messages = delayed_with_message + delayed_without_message
    bounce_rate = _rate(bounced, attempted)
    complaint_rate = _rate(complained, attempted)
    delay_rate = _rate(delayed_messages, max(attempted, delayed_messages))

    def signal(
        *,
        kind: str,
        severity: str,
        title: str,
        dedupe_key: str,
        row_count: int,
        rate: Optional[float],
        threshold: float,
    ) -> dict[str, Any]:
        return {
            "kind": kind,
            "severity": severity,
            "owner": "Email",
            "title": title,
            "dedupe_key": dedupe_key,
            "payload": {
                "window_days": ALERT_WINDOW_DAYS,
                "attempted": attempted,
                "delivered": delivered,
                "bounced": bounced,
                "complained": complained,
                "delayed": delayed_messages,
                "count": row_count,
                "rate_pct": rate,
                "threshold_pct": threshold,
            },
        }

    signals: list[dict[str, Any]] = []
    if bounce_rate is not None and bounce_rate >= ALERT_BOUNCE_PCT:
        signals.append(
            signal(
                kind="email.bounce_rate",
                severity="high",
                title="Transactional email bounce rate is at or above 2%",
                dedupe_key="email.bounce_rate",
                row_count=bounced,
                rate=bounce_rate,
                threshold=ALERT_BOUNCE_PCT,
            )
        )
    if complaint_rate is not None and complaint_rate >= ALERT_COMPLAINT_PCT:
        signals.append(
            signal(
                kind="email.complaint_rate",
                severity="critical",
                title="Transactional email complaint rate is at or above 0.1%",
                dedupe_key="email.complaint_rate",
                row_count=complained,
                rate=complaint_rate,
                threshold=ALERT_COMPLAINT_PCT,
            )
        )
    if delay_rate is not None and delay_rate >= ALERT_DELAY_PCT:
        signals.append(
            signal(
                kind="email.delay_rate",
                severity="high",
                title="Transactional email delay rate is at or above 1%",
                dedupe_key="email.delay_rate",
                row_count=delayed_messages,
                rate=delay_rate,
                threshold=ALERT_DELAY_PCT,
            )
        )
    return signals
