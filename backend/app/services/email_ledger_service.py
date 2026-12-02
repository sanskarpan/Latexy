"""Unified outbound email ledger and signed-provider reconciliation.

The ledger is the operator-facing source of truth for "what did we send and
what did the provider do with it". It complements, and deliberately does not
replace, ``document_email_deliveries`` (the retry state machine for compiled
attachments).

Rows are created in two ways:

* a local submission that returns a durable provider message id records the
  attempt, its stream/category and a bounded failure label;
* the first signed provider event for an unknown message id imports a
  ``source="provider"`` row, which is how Better Auth verification/reset mail
  sent by the frontend is reconciled even though it never passes through the
  backend email service.

Idempotency is enforced by unique ``(provider, provider_message_id)`` and
``(provider, idempotency_key)`` constraints plus a deterministic status
transition. Replayed webhooks and retried submissions update one row instead
of inflating counts.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Mapping, Optional
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.models import EmailOutboundMessage
from .email_privacy import recipient_digest

PROVIDER = "resend"
SOURCE_LOCAL = "local"
SOURCE_PROVIDER = "provider"

STREAM_TRANSACTIONAL = "transactional"
STREAM_MARKETING = "marketing"
STREAM_UNKNOWN = "unknown"
VALID_STREAMS = frozenset({STREAM_TRANSACTIONAL, STREAM_MARKETING, STREAM_UNKNOWN})

STATUS_QUEUED = "queued"
STATUS_ACCEPTED = "accepted"
STATUS_DELAYED = "delayed"
STATUS_DELIVERED = "delivered"
STATUS_BOUNCED = "bounced"
STATUS_COMPLAINED = "complained"
STATUS_FAILED = "failed"
STATUS_REJECTED = "rejected"
STATUS_SUPPRESSED = "suppressed"

# Statuses that describe a provider outcome and must not be replaced by a
# later, weaker event (for example a delayed notice after delivery).
TERMINAL_STATUSES = frozenset(
    {
        STATUS_DELIVERED,
        STATUS_BOUNCED,
        STATUS_COMPLAINED,
        STATUS_FAILED,
        STATUS_REJECTED,
        STATUS_SUPPRESSED,
    }
)
_STATUS_RANK = {
    STATUS_QUEUED: 0,
    STATUS_ACCEPTED: 1,
    STATUS_DELAYED: 2,
    # Terminal outcomes can still supersede each other in a meaningful order:
    # a delivered message that later complains must show the complaint, while a
    # complaint must never be replaced by a late "delivered" notice.
    STATUS_REJECTED: 2,
    STATUS_FAILED: 3,
    STATUS_SUPPRESSED: 3,
    STATUS_DELIVERED: 4,
    STATUS_BOUNCED: 5,
    STATUS_COMPLAINED: 5,
}
_TERMINAL_PRIORITY = {
    STATUS_REJECTED: 1,
    STATUS_FAILED: 2,
    STATUS_SUPPRESSED: 2,
    STATUS_DELIVERED: 3,
    STATUS_BOUNCED: 4,
    STATUS_COMPLAINED: 4,
}

_LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_ID_RE = re.compile(r"^[A-Za-z0-9_.:=+-]{1,255}$")
_FAILURE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

_EVENT_STATUS = {
    "email.sent": STATUS_ACCEPTED,
    "email.delivered": STATUS_DELIVERED,
    "email.delivery_delayed": STATUS_DELAYED,
    "email.bounced": STATUS_BOUNCED,
    "email.complained": STATUS_COMPLAINED,
    "email.failed": STATUS_FAILED,
    "email.suppressed": STATUS_SUPPRESSED,
}


def _clean_id(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text or _ID_RE.fullmatch(text) is None:
        return None
    return text[:255]


def _clean_label(value: Any, *, default: str) -> str:
    text = str(value or "").strip().lower().replace("-", "_")
    return text if _LABEL_RE.fullmatch(text) else default


def _clean_stream(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in VALID_STREAMS else STREAM_UNKNOWN


def _clean_failure_code(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or _FAILURE_RE.fullmatch(text) is None:
        return None
    return text[:64]


def _tag_value(tags: Mapping[str, Any] | None, key: str) -> Optional[str]:
    if not isinstance(tags, Mapping):
        return None
    value = tags.get(key)
    return str(value) if value else None


def provider_tags(data: Mapping[str, Any]) -> dict[str, str]:
    """Extract the bounded category/stream tags Resend echoes on webhooks."""
    raw = data.get("tags")
    tags: dict[str, str] = {}
    if isinstance(raw, Mapping):
        items = raw.items()
    elif isinstance(raw, (list, tuple)):
        items = (
            (item.get("name"), item.get("value"))
            for item in raw
            if isinstance(item, Mapping)
        )
    else:
        return tags
    for name, value in items:
        if name in {"category", "stream"} and isinstance(value, str):
            text = value.strip().lower()
            if text:
                tags[str(name)] = text[:48]
    return tags


def status_for_event(event_type: str, bounce_type: str | None) -> Optional[str]:
    status = _EVENT_STATUS.get(event_type)
    if status == STATUS_BOUNCED and bounce_type == "transient":
        # A soft bounce remains retryable at the provider; keep it in the
        # in-flight bucket so a later delivery can supersede it.
        return STATUS_DELAYED
    return status


def _should_advance(
    current: str,
    incoming: str,
    *,
    retryable: bool,
    is_attempt: bool,
) -> bool:
    if incoming == current:
        return True
    if is_attempt and incoming == STATUS_ACCEPTED and current in {
        STATUS_FAILED,
        STATUS_REJECTED,
    }:
        # A retried submission with the same idempotency key succeeded.
        return True
    if current in TERMINAL_STATUSES:
        if incoming in _TERMINAL_PRIORITY:
            return _TERMINAL_PRIORITY[incoming] > _TERMINAL_PRIORITY.get(current, 0)
        upgradeable = {STATUS_ACCEPTED, STATUS_DELAYED}
        if current == STATUS_REJECTED and incoming in upgradeable | {STATUS_DELIVERED}:
            # A local permanent-rejection label can be wrong (for example a
            # gateway 4xx after the provider already accepted); authoritative
            # provider acceptance wins.
            return True
        if current == STATUS_FAILED and retryable and incoming in upgradeable:
            return True
        return False
    return _STATUS_RANK.get(incoming, -1) >= _STATUS_RANK.get(current, -1)


def _failure_code_for_status(status: str) -> str | None:
    """Return the bounded operator label for one terminal provider outcome."""
    return {
        STATUS_FAILED: "provider_failed",
        STATUS_SUPPRESSED: "provider_suppressed",
        STATUS_BOUNCED: "bounce",
        STATUS_COMPLAINED: "complaint",
    }.get(status)


def _apply(
    row: EmailOutboundMessage,
    *,
    status: str,
    occurred_at: datetime,
    retryable: bool,
    is_attempt: bool,
    provider_message_id: str | None = None,
    provider_status_code: int | None = None,
    failure_code: str | None = None,
    recipient_hash: str | None = None,
) -> None:
    if is_attempt:
        row.attempts = int(row.attempts or 0) + 1
        row.provider_status_code = provider_status_code
    if provider_message_id and not row.provider_message_id:
        row.provider_message_id = provider_message_id
    if recipient_hash and not row.recipient_hash:
        row.recipient_hash = recipient_hash

    advance = _should_advance(
        str(row.status or STATUS_QUEUED),
        status,
        retryable=retryable,
        is_attempt=is_attempt,
    )
    if advance:
        row.status = status
        # Retryability and failure labels belong to the governing status. A
        # late/stale event that cannot advance the row (for example a delayed
        # notice after delivery) must not mark a delivered row retryable or
        # overwrite its failure reason.
        row.retryable = retryable
        if status in {STATUS_ACCEPTED, STATUS_DELIVERED, STATUS_DELAYED}:
            row.failure_code = None
        elif failure_code:
            row.failure_code = failure_code
        if status in {STATUS_ACCEPTED, STATUS_DELIVERED, STATUS_BOUNCED, STATUS_COMPLAINED}:
            if row.accepted_at is None:
                row.accepted_at = occurred_at
        if status == STATUS_DELIVERED:
            row.delivered_at = row.delivered_at or occurred_at
        elif status == STATUS_DELAYED:
            row.delayed_at = row.delayed_at or occurred_at
        elif status == STATUS_BOUNCED:
            row.bounced_at = row.bounced_at or occurred_at
        elif status == STATUS_COMPLAINED:
            row.complained_at = row.complained_at or occurred_at
        elif status in {STATUS_FAILED, STATUS_REJECTED, STATUS_SUPPRESSED}:
            row.failed_at = row.failed_at or occurred_at
    row.last_event_at = occurred_at
    row.updated_at = datetime.now(timezone.utc)


async def _find_row(
    db: AsyncSession,
    *,
    provider_message_id: str | None,
    idempotency_key: str | None,
) -> EmailOutboundMessage | None:
    if idempotency_key:
        row = (
            await db.execute(
                select(EmailOutboundMessage).where(
                    EmailOutboundMessage.provider == PROVIDER,
                    EmailOutboundMessage.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one_or_none()
        if row is not None:
            return row
    if provider_message_id:
        return (
            await db.execute(
                select(EmailOutboundMessage).where(
                    EmailOutboundMessage.provider == PROVIDER,
                    EmailOutboundMessage.provider_message_id == provider_message_id,
                )
            )
        ).scalar_one_or_none()
    return None


async def _insert_or_recover(
    db: AsyncSession,
    row: EmailOutboundMessage,
    *,
    provider_message_id: str | None,
    idempotency_key: str | None,
) -> EmailOutboundMessage | None:
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
        return row
    except IntegrityError:
        # Another worker won the unique key. Re-read the winner; if it is not
        # visible yet, leave the event/attempt unlinked rather than failing the
        # provider webhook or the send path.
        try:
            db.expunge(row)
        except Exception:
            pass
        return await _find_row(
            db,
            provider_message_id=provider_message_id,
            idempotency_key=idempotency_key,
        )


async def record_send_attempt(
    db: AsyncSession,
    *,
    category: str,
    recipient_email: str | None,
    accepted: bool,
    stream: str = STREAM_TRANSACTIONAL,
    transient: bool = False,
    provider_message_id: str | None = None,
    provider_status_code: int | None = None,
    idempotency_key: str | None = None,
    failure_code: str | None = None,
    now: datetime | None = None,
) -> EmailOutboundMessage | None:
    """Record one local submission outcome without exposing recipient data.

    Returns the ledger row, or ``None`` when an accepted send has no durable
    provider id (silently dropping the row is better than leaving a row that
    can never be reconciled to provider events; the document-delivery state
    machine and provider-event import still cover that traffic).
    """
    message_id = _clean_id(provider_message_id)
    key = _clean_id(idempotency_key)
    if accepted and not message_id:
        # Without a provider id the row can never be reconciled to an event;
        # provider-event ingestion will import the real message instead.
        return None

    now = now or datetime.now(timezone.utc)
    safe_category = _clean_label(category, default="transactional")
    safe_stream = _clean_stream(stream)
    safe_failure = _clean_failure_code(
        failure_code
        or ("provider_transient" if transient else None if accepted else "provider_rejected")
    )
    status = (
        STATUS_ACCEPTED
        if accepted
        else (STATUS_FAILED if transient else STATUS_REJECTED)
    )
    recipient_hash = recipient_digest(recipient_email)

    row = await _find_row(
        db, provider_message_id=message_id, idempotency_key=key
    )
    if row is not None:
        if row.source == SOURCE_LOCAL:
            row.category = safe_category
            row.stream = safe_stream
            row.idempotency_key = row.idempotency_key or key
        _apply(
            row,
            status=status,
            occurred_at=now,
            retryable=bool(transient),
            is_attempt=True,
            provider_message_id=message_id,
            provider_status_code=provider_status_code,
            failure_code=safe_failure,
            recipient_hash=recipient_hash,
        )
        await db.commit()
        return row

    row = EmailOutboundMessage(
        id=str(uuid4()),
        provider=PROVIDER,
        provider_message_id=message_id,
        idempotency_key=key,
        stream=safe_stream,
        category=safe_category,
        source=SOURCE_LOCAL,
        recipient_hash=recipient_hash,
        status=STATUS_QUEUED,
        retryable=bool(transient),
        provider_status_code=provider_status_code,
        failure_code=safe_failure,
        attempts=0,
        created_at=now,
        updated_at=now,
    )
    _apply(
        row,
        status=status,
        occurred_at=now,
        retryable=bool(transient),
        is_attempt=True,
        provider_message_id=message_id,
        provider_status_code=provider_status_code,
        failure_code=safe_failure,
        recipient_hash=recipient_hash,
    )
    inserted = await _insert_or_recover(
        db,
        row,
        provider_message_id=message_id,
        idempotency_key=key,
    )
    if inserted is not row and inserted is not None:
        _apply(
            inserted,
            status=status,
            occurred_at=now,
            retryable=bool(transient),
            is_attempt=True,
            provider_message_id=message_id,
            provider_status_code=provider_status_code,
            failure_code=safe_failure,
            recipient_hash=recipient_hash,
        )
    await db.commit()
    return inserted


async def reconcile_provider_event(
    db: AsyncSession,
    *,
    event_type: str,
    provider_message_id: str | None,
    recipient_hash: str | None,
    bounce_type: str | None,
    occurred_at: datetime,
    tags: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> EmailOutboundMessage | None:
    """Apply one normalized provider event to the ledger (no commit).

    Unknown/message-less events are left for the append-only event inbox; they
    cannot be attributed to a single outbound row.
    """
    message_id = _clean_id(provider_message_id)
    status = status_for_event(event_type, bounce_type)
    if not message_id or status is None:
        return None

    now = now or datetime.now(timezone.utc)
    retryable = status == STATUS_DELAYED
    row = await _find_row(
        db, provider_message_id=message_id, idempotency_key=None
    )
    if row is None:
        category = _clean_label(
            _tag_value(tags, "category"), default="provider_reconciled"
        )
        stream = _clean_stream(_tag_value(tags, "stream") or STREAM_UNKNOWN)
        failure_code = _failure_code_for_status(status)
        row = EmailOutboundMessage(
            id=str(uuid4()),
            provider=PROVIDER,
            provider_message_id=message_id,
            idempotency_key=None,
            stream=stream,
            category=category,
            source=SOURCE_PROVIDER,
            recipient_hash=recipient_hash,
            status=STATUS_QUEUED,
            retryable=retryable,
            provider_status_code=None,
            failure_code=failure_code,
            attempts=1,
            created_at=now,
            updated_at=now,
        )
        _apply(
            row,
            status=status,
            occurred_at=occurred_at,
            retryable=retryable,
            is_attempt=False,
            provider_message_id=message_id,
            failure_code=failure_code,
            recipient_hash=recipient_hash,
        )
        inserted = await _insert_or_recover(
            db,
            row,
            provider_message_id=message_id,
            idempotency_key=None,
        )
        if inserted is not row and inserted is not None:
            _apply(
                inserted,
                status=status,
                occurred_at=occurred_at,
                retryable=retryable,
                is_attempt=False,
                provider_message_id=message_id,
                failure_code=failure_code,
                recipient_hash=recipient_hash,
            )
        return inserted

    _apply(
        row,
        status=status,
        occurred_at=occurred_at,
        retryable=retryable,
        is_attempt=False,
        provider_message_id=message_id,
        failure_code=_failure_code_for_status(status) or row.failure_code,
        recipient_hash=recipient_hash,
    )
    return row
