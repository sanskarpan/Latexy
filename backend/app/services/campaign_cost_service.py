"""Campaign cost ledger and aggregate campaign ROI reporting (#2070).

The cost ledger stores only admin-entered paid-media spend (campaign/source,
period, integer minor-unit amount, ISO-4217 currency, bounded notes). Every
create, correction, deletion, and import batch is recorded in the append-only
``admin_audit_log`` in the same transaction.

The reporting surface joins the cost ledger to the existing consent-aware,
first-touch acquisition records:

* ``usage_analytics`` rows with ``action='traffic_signup'`` copied from the
  server-stored, allowlisted landing row, and
* consented ``trial_attributions`` rows when no signup attribution exists.

Campaign labels are never guessed from source or free text: a signup with no
stored ``utm_campaign`` (or no consent) stays explicitly ``unattributed``.
Only first-touch attribution is available, so multi-touch allocation is
labelled as not inferred rather than fabricated. Reports are aggregate-only
with a five-cohort suppression floor and never return user ids, emails, IP
addresses, tokens, or payment credentials.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..database import models
from .admin_audit_service import AdminActor, record_admin_audit
from .analytics_definitions import (
    PAID_CONVERSION_PAYMENT_STATUSES,
    REVENUE_PAYMENT_STATUSES,
    SETTLED_REFUND_STATUSES,
    cohort_context,
    exclude_internal_user,
)
from .traffic_source_service import (
    SIGNUP_ACTION,
    resolve_period,
    validate_stored_attribution,
)

CampaignCost = models.CampaignCost
UsageAnalytics = models.UsageAnalytics
TrialAttribution = models.TrialAttribution
User = models.User
Payment = models.Payment
PaymentRefund = models.PaymentRefund

MIN_COHORT_SIZE = 5
MAX_NOTES_LENGTH = 500
MAX_SPEND_MINOR = 1_000_000_000_000_000
MAX_IMPORT_ROWS = 100
MAX_LIST_LIMIT = 500
MAX_CAMPAIGN_ROWS = 100
MAX_COST_ROWS = 20_000
MAX_COHORT_USERS = 200_000

LABEL_MAX_LENGTH = 64
_LABEL_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._~+-]{0,63}$")
_CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")
_MAX_PERIOD_DAYS = 366

# Active ISO-4217 currencies supported by the cost ledger, mapped to their
# minor-unit exponent. Rejecting unknown three-letter codes (for example
# ``ZZZ``) keeps client-side and server-side formatting on the same units.
_ZERO_DECIMAL_CURRENCIES = frozenset(
    {
        "BIF",
        "CLP",
        "DJF",
        "GNF",
        "ISK",
        "JPY",
        "KMF",
        "KRW",
        "PYG",
        "RWF",
        "UGX",
        "UYI",
        "VND",
        "VUV",
        "XAF",
        "XOF",
        "XPF",
    }
)
_THREE_DECIMAL_CURRENCIES = frozenset(
    {"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"}
)
_FOUR_DECIMAL_CURRENCIES = frozenset({"CLF", "UYW"})
_TWO_DECIMAL_CURRENCIES = frozenset(
    {
        "AED",
        "AFN",
        "ALL",
        "AMD",
        "ANG",
        "AOA",
        "ARS",
        "AUD",
        "AWG",
        "AZN",
        "BAM",
        "BBD",
        "BDT",
        "BGN",
        "BMD",
        "BND",
        "BOB",
        "BOV",
        "BRL",
        "BSD",
        "BTN",
        "BWP",
        "BYN",
        "BZD",
        "CAD",
        "CDF",
        "CHE",
        "CHF",
        "CHW",
        "CNY",
        "COP",
        "COU",
        "CRC",
        "CUP",
        "CVE",
        "CZK",
        "DKK",
        "DOP",
        "DZD",
        "EGP",
        "ERN",
        "ETB",
        "EUR",
        "FJD",
        "FKP",
        "GBP",
        "GEL",
        "GHS",
        "GIP",
        "GMD",
        "GTQ",
        "GYD",
        "HKD",
        "HNL",
        "HTG",
        "HUF",
        "IDR",
        "ILS",
        "INR",
        "IRR",
        "JMD",
        "KES",
        "KGS",
        "KHR",
        "KPW",
        "KYD",
        "KZT",
        "LAK",
        "LBP",
        "LKR",
        "LRD",
        "LSL",
        "MAD",
        "MDL",
        "MGA",
        "MKD",
        "MMK",
        "MNT",
        "MOP",
        "MRU",
        "MUR",
        "MVR",
        "MWK",
        "MXN",
        "MXV",
        "MYR",
        "MZN",
        "NAD",
        "NGN",
        "NIO",
        "NOK",
        "NPR",
        "NZD",
        "PAB",
        "PEN",
        "PGK",
        "PHP",
        "PKR",
        "PLN",
        "QAR",
        "RON",
        "RSD",
        "RUB",
        "SAR",
        "SBD",
        "SCR",
        "SDG",
        "SEK",
        "SGD",
        "SHP",
        "SLE",
        "SLL",
        "SOS",
        "SRD",
        "SSP",
        "STN",
        "SVC",
        "SYP",
        "SZL",
        "THB",
        "TJS",
        "TMT",
        "TOP",
        "TRY",
        "TTD",
        "TWD",
        "TZS",
        "UAH",
        "USD",
        "USN",
        "UYU",
        "UZS",
        "VED",
        "VES",
        "WST",
        "XCD",
        "XCG",
        "YER",
        "ZAR",
        "ZMW",
        "ZWG",
        "ZWL",
    }
)
CURRENCY_EXPONENTS: dict[str, int] = {
    **{code: 0 for code in _ZERO_DECIMAL_CURRENCIES},
    **{code: 2 for code in _TWO_DECIMAL_CURRENCIES},
    **{code: 3 for code in _THREE_DECIMAL_CURRENCIES},
    **{code: 4 for code in _FOUR_DECIMAL_CURRENCIES},
}


class CampaignCostConflict(Exception):
    """Raised when a cost entry would duplicate an existing ledger key."""


def currency_exponent(currency: str) -> int:
    """Return the ISO-4217 minor-unit exponent (2 for unknown legacy rows)."""

    return CURRENCY_EXPONENTS.get(str(currency).strip().upper(), 2)


def is_supported_currency(currency: str) -> bool:
    return str(currency).strip().upper() in CURRENCY_EXPONENTS

UNATTRIBUTED_LABEL = "unattributed"
NOT_SET_LABEL = "not set"
FIRST_TOUCH_MODEL = "first_touch"
MULTI_TOUCH_STATUS = "not_inferred"

AUDIT_TARGET_TYPE = "campaign_cost"
AUDIT_ACTION_CREATED = "admin.campaign_cost.created"
AUDIT_ACTION_UPDATED = "admin.campaign_cost.updated"
AUDIT_ACTION_DELETED = "admin.campaign_cost.deleted"
AUDIT_ACTION_IMPORTED = "admin.campaign_cost.imported"

_USER_CELL_KEYS = (
    "attributed_signups",
    "paid_conversions",
    "revenue_minor",
    "cac_minor",
    "roas",
    "payback_months",
)


def _default_currency() -> str:
    configured = str(getattr(settings, "BILLING_CURRENCY", "") or "INR").strip().upper()
    return configured if configured in CURRENCY_EXPONENTS else "INR"


def normalize_label(value: Any, *, field: str) -> str:
    """Normalize and validate a bounded allowlisted UTM-style label."""

    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    cleaned = value.strip().lower()
    if (
        not cleaned
        or len(cleaned) > LABEL_MAX_LENGTH
        or _LABEL_PATTERN.fullmatch(cleaned) is None
    ):
        raise ValueError(
            f"{field} must be 1-{LABEL_MAX_LENGTH} lowercase letters, digits, or ._~+-"
        )
    return cleaned


def normalize_optional_label(value: Any, *, field: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return normalize_label(value, field=field)


def normalize_currency(value: Any, *, required: bool = True) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ValueError("currency must be a three-letter ISO code")
        return None
    if not isinstance(value, str):
        raise ValueError("currency must be a three-letter ISO code")
    cleaned = value.strip().upper()
    if _CURRENCY_PATTERN.fullmatch(cleaned) is None:
        raise ValueError("currency must be a three-letter ISO code")
    if cleaned == "XXX":
        raise ValueError("currency must be a real ISO-4217 code, not XXX")
    if cleaned not in CURRENCY_EXPONENTS:
        raise ValueError("currency must be a supported ISO-4217 code")
    return cleaned


def normalize_spend_minor(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("spend_minor must be a positive integer in minor units")
    if value <= 0:
        raise ValueError("spend_minor must be greater than zero")
    if value > MAX_SPEND_MINOR:
        raise ValueError("spend_minor exceeds the supported maximum")
    return value


def _normalize_date(value: Any, *, field: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)") from exc
    raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD)")


def normalize_period(start: Any, end: Any) -> tuple[date, date]:
    period_start = _normalize_date(start, field="period_start")
    period_end = _normalize_date(end, field="period_end")
    if period_end < period_start:
        raise ValueError("period_end must be on or after period_start")
    if (period_end - period_start).days > _MAX_PERIOD_DAYS:
        raise ValueError("cost period cannot exceed 366 days")
    return period_start, period_end


def normalize_notes(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("notes must be a string or null")
    if any(ord(character) < 32 and character not in "\n\r\t" for character in value):
        raise ValueError("notes contain unsupported control characters")
    cleaned = " ".join(value.split())
    if not cleaned:
        return None
    if len(cleaned) > MAX_NOTES_LENGTH:
        raise ValueError(f"notes cannot exceed {MAX_NOTES_LENGTH} characters")
    return cleaned


def normalize_entry_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one create/import row into a normalized column mapping."""

    if not isinstance(payload, Mapping):
        raise ValueError("row must be an object")
    unknown = set(payload) - {
        "campaign",
        "source",
        "period_start",
        "period_end",
        "spend_minor",
        "currency",
        "notes",
    }
    if unknown:
        raise ValueError(f"unsupported fields: {', '.join(sorted(map(str, unknown)))}")

    period_start, period_end = normalize_period(
        payload.get("period_start"), payload.get("period_end")
    )
    return {
        "campaign": normalize_label(payload.get("campaign"), field="campaign"),
        "source": normalize_optional_label(payload.get("source"), field="source"),
        "period_start": period_start,
        "period_end": period_end,
        "spend_minor": normalize_spend_minor(payload.get("spend_minor")),
        "currency": normalize_currency(payload.get("currency") or "INR"),
        "notes": normalize_notes(payload.get("notes")),
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _entry_snapshot(row: CampaignCost) -> dict[str, Any]:
    return {
        "campaign": row.campaign,
        "source": row.source,
        "period_start": row.period_start.isoformat(),
        "period_end": row.period_end.isoformat(),
        "spend_minor": int(row.spend_minor),
        "currency": row.currency,
        "notes": row.notes,
    }


def serialize_entry(row: CampaignCost) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "campaign": row.campaign,
        "source": row.source,
        "period_start": row.period_start.isoformat(),
        "period_end": row.period_end.isoformat(),
        "spend_minor": int(row.spend_minor),
        "currency": row.currency,
        "currency_exponent": currency_exponent(row.currency),
        "notes": row.notes,
        "created_by": row.created_by,
        "updated_by": row.updated_by,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _validated_entry_id(value: Any) -> str:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise KeyError("Campaign cost not found") from exc


async def _get_entry(
    db: AsyncSession, entry_id: str, *, lock: bool = False
) -> CampaignCost:
    normalized_id = _validated_entry_id(entry_id)
    stmt = select(CampaignCost).where(CampaignCost.id == normalized_id)
    if lock:
        stmt = stmt.with_for_update()
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise KeyError("Campaign cost not found")
    return row


def _require_reason(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("reason is required for cost corrections")
    cleaned = " ".join(value.split())
    if len(cleaned) < 3 or len(cleaned) > 500:
        raise ValueError("reason must be 3-500 characters")
    return cleaned


def _natural_key(
    campaign: Any,
    source: Any,
    period_start: Any,
    period_end: Any,
    currency: Any,
) -> tuple[str, str, Any, Any, str]:
    """Canonical duplicate key: campaign/source/period/currency (source '' if unset)."""

    return (
        str(campaign),
        "" if source is None else str(source),
        period_start,
        period_end,
        str(currency),
    )


def _key_from_cleaned(cleaned: Mapping[str, Any]) -> tuple[str, str, Any, Any, str]:
    return _natural_key(
        cleaned["campaign"],
        cleaned["source"],
        cleaned["period_start"],
        cleaned["period_end"],
        cleaned["currency"],
    )


def _duplicate_message() -> str:
    return (
        "A cost entry already exists for this campaign, source, period, and currency; "
        "correct the existing entry instead of adding a duplicate"
    )


async def _find_existing_keys(
    db: AsyncSession,
    keys: Sequence[tuple[str, str, Any, Any, str]],
    *,
    exclude_id: str | None = None,
) -> set[tuple[str, str, Any, Any, str]]:
    if not keys:
        return set()
    conditions = []
    for campaign, source, period_start, period_end, currency in keys:
        condition = and_(
            CampaignCost.campaign == campaign,
            func.coalesce(CampaignCost.source, "") == source,
            CampaignCost.period_start == period_start,
            CampaignCost.period_end == period_end,
            CampaignCost.currency == currency,
        )
        if exclude_id is not None:
            condition = and_(condition, CampaignCost.id != exclude_id)
        conditions.append(condition)
    rows = (
        await db.execute(
            select(
                CampaignCost.campaign,
                func.coalesce(CampaignCost.source, ""),
                CampaignCost.period_start,
                CampaignCost.period_end,
                CampaignCost.currency,
            ).where(or_(*conditions))
        )
    ).all()
    return {
        _natural_key(campaign, source, period_start, period_end, currency)
        for campaign, source, period_start, period_end, currency in rows
    }


async def create_entry(
    db: AsyncSession,
    *,
    actor: AdminActor,
    request: Any,
    payload: Mapping[str, Any],
    reason: str | None = None,
) -> dict[str, Any]:
    cleaned = normalize_entry_payload(payload)
    cleaned_reason = normalize_notes(reason) if reason is not None else None
    if await _find_existing_keys(db, [_key_from_cleaned(cleaned)]):
        raise CampaignCostConflict(_duplicate_message())
    row = CampaignCost(
        **cleaned,
        created_by=actor.user_id[:36],
        updated_by=actor.user_id[:36],
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise CampaignCostConflict(_duplicate_message()) from exc
    await record_admin_audit(
        db,
        actor=actor,
        action=AUDIT_ACTION_CREATED,
        target_type=AUDIT_TARGET_TYPE,
        target_id=str(row.id),
        reason=cleaned_reason,
        after=_entry_snapshot(row),
        request=request,
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CampaignCostConflict(_duplicate_message()) from exc
    await db.refresh(row)
    return serialize_entry(row)


async def update_entry(
    db: AsyncSession,
    *,
    actor: AdminActor,
    request: Any,
    entry_id: str,
    updates: Mapping[str, Any],
    reason: str,
) -> dict[str, Any]:
    cleaned_reason = _require_reason(reason)
    if not updates:
        raise ValueError("No changes provided")
    unknown = set(updates) - {
        "campaign",
        "source",
        "period_start",
        "period_end",
        "spend_minor",
        "currency",
        "notes",
    }
    if unknown:
        raise ValueError(f"unsupported fields: {', '.join(sorted(map(str, unknown)))}")

    row = await _get_entry(db, entry_id, lock=True)
    before = _entry_snapshot(row)

    proposed = {
        "campaign": row.campaign,
        "source": row.source,
        "period_start": row.period_start,
        "period_end": row.period_end,
        "spend_minor": int(row.spend_minor),
        "currency": row.currency,
        "notes": row.notes,
    }
    if "campaign" in updates:
        proposed["campaign"] = normalize_label(updates["campaign"], field="campaign")
    if "source" in updates:
        proposed["source"] = normalize_optional_label(updates["source"], field="source")
    if "period_start" in updates or "period_end" in updates:
        start_value = updates.get("period_start", proposed["period_start"])
        end_value = updates.get("period_end", proposed["period_end"])
        proposed["period_start"], proposed["period_end"] = normalize_period(
            start_value, end_value
        )
    if "spend_minor" in updates:
        proposed["spend_minor"] = normalize_spend_minor(updates["spend_minor"])
    if "currency" in updates:
        proposed["currency"] = normalize_currency(updates["currency"])
    if "notes" in updates:
        proposed["notes"] = normalize_notes(updates["notes"])

    if proposed == {
        "campaign": row.campaign,
        "source": row.source,
        "period_start": row.period_start,
        "period_end": row.period_end,
        "spend_minor": int(row.spend_minor),
        "currency": row.currency,
        "notes": row.notes,
    }:
        raise ValueError("No changes provided")

    if await _find_existing_keys(
        db, [_key_from_cleaned(proposed)], exclude_id=str(row.id)
    ):
        raise CampaignCostConflict(_duplicate_message())

    for key, value in proposed.items():
        setattr(row, key, value)
    row.updated_by = actor.user_id[:36]
    row.updated_at = datetime.now(timezone.utc)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise CampaignCostConflict(_duplicate_message()) from exc
    after = _entry_snapshot(row)
    await record_admin_audit(
        db,
        actor=actor,
        action=AUDIT_ACTION_UPDATED,
        target_type=AUDIT_TARGET_TYPE,
        target_id=str(row.id),
        reason=cleaned_reason,
        before=before,
        after=after,
        request=request,
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CampaignCostConflict(_duplicate_message()) from exc
    await db.refresh(row)
    return serialize_entry(row)


async def delete_entry(
    db: AsyncSession,
    *,
    actor: AdminActor,
    request: Any,
    entry_id: str,
    reason: str,
) -> dict[str, Any]:
    cleaned_reason = _require_reason(reason)
    row = await _get_entry(db, entry_id, lock=True)
    before = _entry_snapshot(row)
    entry_key = str(row.id)
    await record_admin_audit(
        db,
        actor=actor,
        action=AUDIT_ACTION_DELETED,
        target_type=AUDIT_TARGET_TYPE,
        target_id=entry_key,
        reason=cleaned_reason,
        before=before,
        after=None,
        request=request,
    )
    await db.delete(row)
    await db.commit()
    return {"id": entry_key, "deleted": True}


async def import_entries(
    db: AsyncSession,
    *,
    actor: AdminActor,
    request: Any,
    rows: Sequence[Mapping[str, Any]],
    reason: str | None = None,
) -> dict[str, Any]:
    """Atomically validate and create a bounded batch of cost entries."""

    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        raise ValueError("rows must be a list")
    if len(rows) == 0:
        raise ValueError("At least one row is required")
    if len(rows) > MAX_IMPORT_ROWS:
        raise ValueError(f"Import is limited to {MAX_IMPORT_ROWS} rows per request")

    cleaned_rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, item in enumerate(rows):
        try:
            cleaned = normalize_entry_payload(item)
        except ValueError as exc:
            errors.append(f"row {index + 1}: {exc}")
            continue
        cleaned_rows.append(cleaned)
    if errors:
        # Fail the whole batch rather than creating a surprising partial import.
        raise ValueError("; ".join(errors[:10]))

    seen_in_batch: dict[tuple[str, str, Any, Any, str], int] = {}
    keys: list[tuple[str, str, Any, Any, str]] = []
    for index, cleaned in enumerate(cleaned_rows, start=1):
        key = _key_from_cleaned(cleaned)
        if key in seen_in_batch:
            raise CampaignCostConflict(
                f"row {index} duplicates row {seen_in_batch[key]} in the same import "
                "batch (campaign/source/period/currency must be unique)"
            )
        seen_in_batch[key] = index
        keys.append(key)
    existing_keys = await _find_existing_keys(db, keys)
    for index, key in enumerate(keys, start=1):
        if key in existing_keys:
            raise CampaignCostConflict(
                f"row {index} duplicates an existing cost entry for the same "
                "campaign/source/period/currency; correct the existing entry instead"
            )

    cleaned_reason = normalize_notes(reason) if reason is not None else None
    batch_id = str(uuid4())
    created: list[CampaignCost] = []
    for cleaned in cleaned_rows:
        row = CampaignCost(
            **cleaned,
            created_by=actor.user_id[:36],
            updated_by=actor.user_id[:36],
        )
        db.add(row)
        created.append(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise CampaignCostConflict(_duplicate_message()) from exc

    serialized: list[dict[str, Any]] = []
    for index, row in enumerate(created, start=1):
        await record_admin_audit(
            db,
            actor=actor,
            action=AUDIT_ACTION_IMPORTED,
            target_type=AUDIT_TARGET_TYPE,
            target_id=str(row.id),
            reason=cleaned_reason,
            after=_entry_snapshot(row),
            metadata={"batch_id": batch_id, "row": index},
            request=request,
        )
        serialized.append(serialize_entry(row))
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise CampaignCostConflict(_duplicate_message()) from exc
    return {
        "batch_id": batch_id,
        "created": len(serialized),
        "items": serialized,
    }


async def list_entries(
    db: AsyncSession,
    *,
    campaign: str | None = None,
    currency: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    if limit < 1 or limit > MAX_LIST_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIST_LIMIT}")
    if offset < 0:
        raise ValueError("offset cannot be negative")
    if start_date is not None and end_date is not None and start_date > end_date:
        raise ValueError("start_date must be on or before end_date")

    conditions = []
    if campaign:
        conditions.append(CampaignCost.campaign == normalize_label(campaign, field="campaign"))
    if currency:
        conditions.append(CampaignCost.currency == normalize_currency(currency))
    if start_date is not None:
        conditions.append(CampaignCost.period_end >= start_date)
    if end_date is not None:
        conditions.append(CampaignCost.period_start <= end_date)

    total = int(
        (
            await db.execute(
                select(func.count(CampaignCost.id)).where(*conditions)
            )
        ).scalar()
        or 0
    )
    rows = (
        await db.execute(
            select(CampaignCost)
            .where(*conditions)
            .order_by(
                CampaignCost.period_start.desc(),
                CampaignCost.created_at.desc(),
                CampaignCost.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    return {
        "items": [serialize_entry(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


# --------------------------------------------------------------------------- #
# Report building                                                             #
# --------------------------------------------------------------------------- #


def _safe_share(count: int) -> bool:
    return count == 0 or count >= MIN_COHORT_SIZE


def _complement_is_small(signups: int, paid_conversions: int) -> bool:
    """True when the inferred non-payer count (signups - paid) is 1-4."""

    inferred_non_payers = signups - paid_conversions
    return 0 < inferred_non_payers < MIN_COHORT_SIZE


def _ratios(
    *,
    spend_minor: int,
    paid_conversions: int,
    revenue_minor: int,
    period_months: float,
) -> dict[str, float | None]:
    # No recorded spend means CAC is undefined, not zero: organic/no-cost
    # cohorts must not be displayed as a 0.00 acquisition cost.
    cac_minor = (
        round(spend_minor / paid_conversions, 2)
        if spend_minor > 0 and paid_conversions > 0
        else None
    )
    roas = (
        round(revenue_minor / spend_minor, 4) if spend_minor > 0 else None
    )
    payback_months: float | None = None
    if spend_minor > 0 and revenue_minor > 0 and period_months > 0:
        monthly_revenue = revenue_minor / period_months
        payback_months = round(spend_minor / monthly_revenue, 2)
    return {
        "cac_minor": cac_minor,
        "roas": roas,
        "payback_months": payback_months,
    }


def _campaign_row(
    *,
    campaign: str,
    cost_sources: Iterable[str],
    acquisition_sources: Iterable[str],
    cost_entry_count: int,
    spend_minor: int,
    currency: str,
    attributed_signups: int,
    paid_conversions: int,
    revenue_minor: int,
    period_months: float,
    cost_entries_extending_outside_range: int = 0,
    spend_minor_entries_extending_outside_range: int = 0,
) -> dict[str, Any]:
    suppressed_cells: list[str] = []
    cell_signups: int | None = attributed_signups
    cell_paid: int | None = paid_conversions
    cell_revenue: int | None = revenue_minor

    if not _safe_share(attributed_signups) or (
        _safe_share(paid_conversions)
        and _complement_is_small(attributed_signups, paid_conversions)
    ):
        # Suppress the entire user-cell block when signups themselves are small
        # or when both counts are visible and signups - paid would reveal a 1-4
        # non-payer complement. When paid is itself 1-4 it is already hidden by
        # the branch below, so the complement is not derivable.
        cell_signups = None
        cell_paid = None
        cell_revenue = None
        suppressed_cells.extend(_USER_CELL_KEYS)
    elif not _safe_share(paid_conversions):
        cell_paid = None
        cell_revenue = None
        suppressed_cells.extend(
            [
                "paid_conversions",
                "revenue_minor",
                "cac_minor",
                "roas",
                "payback_months",
            ]
        )
    elif paid_conversions == 0 and revenue_minor != 0:
        cell_revenue = None
        suppressed_cells.extend(
            ["revenue_minor", "cac_minor", "roas", "payback_months"]
        )

    ratios = _ratios(
        spend_minor=spend_minor,
        paid_conversions=cell_paid if cell_paid is not None else 0,
        revenue_minor=cell_revenue if cell_revenue is not None else 0,
        period_months=period_months,
    )
    if cell_paid is None:
        ratios["cac_minor"] = None
    if cell_revenue is None:
        ratios["roas"] = None
        ratios["payback_months"] = None

    return {
        "campaign": campaign,
        "is_unattributed": False,
        "label": campaign,
        "attribution_model": FIRST_TOUCH_MODEL,
        "cost_sources": sorted(set(cost_sources)),
        "acquisition_sources": sorted(set(acquisition_sources)),
        "cost_entry_count": cost_entry_count,
        "spend_minor": spend_minor,
        "currency": currency,
        "attributed_signups": cell_signups,
        "paid_conversions": cell_paid,
        "revenue_minor": cell_revenue,
        "cac_minor": ratios["cac_minor"],
        "roas": ratios["roas"],
        "payback_months": ratios["payback_months"],
        "suppressed": bool(suppressed_cells),
        "suppressed_cells": sorted(suppressed_cells),
        "cost_entries_extending_outside_range": int(
            cost_entries_extending_outside_range
        ),
        "spend_minor_entries_extending_outside_range": int(
            spend_minor_entries_extending_outside_range
        ),
        "cost_period_extends_outside_range": bool(
            cost_entries_extending_outside_range
        ),
    }


def _unattributed_row(
    *,
    currency: str,
    signups: int,
    paid_conversions: int,
    revenue_minor: int,
) -> dict[str, Any]:
    suppressed_cells: list[str] = []
    cell_signups: int | None = signups
    cell_paid: int | None = paid_conversions
    cell_revenue: int | None = revenue_minor

    if not _safe_share(signups) or (
        _safe_share(paid_conversions)
        and _complement_is_small(signups, paid_conversions)
    ):
        cell_signups = None
        cell_paid = None
        cell_revenue = None
        suppressed_cells.extend(
            ["attributed_signups", "paid_conversions", "revenue_minor"]
        )
    elif not _safe_share(paid_conversions):
        cell_paid = None
        cell_revenue = None
        suppressed_cells.extend(["paid_conversions", "revenue_minor"])
    elif paid_conversions == 0 and revenue_minor != 0:
        cell_revenue = None
        suppressed_cells.extend(["revenue_minor"])

    return {
        "campaign": UNATTRIBUTED_LABEL,
        "is_unattributed": True,
        "label": UNATTRIBUTED_LABEL,
        "attribution_model": UNATTRIBUTED_LABEL,
        "reason": (
            "No consented first-touch utm_campaign is stored for this signup cohort; "
            "these users are reported as unattributed and not allocated to any campaign."
        ),
        "cost_sources": [],
        "acquisition_sources": [],
        "cost_entry_count": 0,
        "spend_minor": 0,
        "currency": currency,
        "attributed_signups": cell_signups,
        "paid_conversions": cell_paid,
        "revenue_minor": cell_revenue,
        "cac_minor": None,
        "roas": None,
        "payback_months": None,
        "suppressed": bool(suppressed_cells),
        "suppressed_cells": sorted(suppressed_cells),
        "cost_entries_extending_outside_range": 0,
        "spend_minor_entries_extending_outside_range": 0,
        "cost_period_extends_outside_range": False,
    }


def _attribution_campaigns(
    *,
    signup_ids: Sequence[str],
    traffic_rows: Sequence[Any],
    trial_rows: Sequence[Any],
) -> tuple[dict[str, tuple[str, str]], dict[str, int]]:
    """Map each user to a validated first-touch (campaign, source) label.

    Returns ``(mapping, basis)``. Values are never derived from source labels
    or guessed from a missing utm_campaign; malformed rows are ignored.
    """

    mapping: dict[str, tuple[str, str]] = {}
    signup_set = set(signup_ids)
    settled: set[str] = set()
    basis = defaultdict(int)

    for user_id, metadata in traffic_rows:
        if user_id is None:
            continue
        key = str(user_id)
        if key not in signup_set or key in settled:
            continue
        # The earliest stored signup-attribution row is the first touch and
        # settles this user even when it carries no utm_campaign. A later
        # trial record must never overwrite that with a guessed/later campaign.
        settled.add(key)
        if not isinstance(metadata, Mapping):
            continue
        attribution = validate_stored_attribution(metadata)
        if attribution is None:
            continue
        raw_campaign = attribution.get("utm_campaign")
        if not raw_campaign:
            continue
        try:
            campaign = normalize_label(raw_campaign, field="campaign")
            source = normalize_optional_label(
                attribution.get("utm_source"), field="source"
            )
        except ValueError:
            continue
        mapping[key] = (campaign, source or NOT_SET_LABEL)
        basis["traffic_signup"] += 1

    for user_id, campaign_value, source_value in trial_rows:
        if user_id is None:
            continue
        key = str(user_id)
        if key not in signup_set or key in settled:
            continue
        # Rows are ordered earliest-first. The first consented trial settles
        # the user; a later row with a campaign is not substituted when the
        # earliest trial had no campaign label.
        settled.add(key)
        if not campaign_value:
            continue
        try:
            campaign = normalize_label(campaign_value, field="campaign")
            source = normalize_optional_label(source_value, field="source")
        except ValueError:
            continue
        mapping[key] = (campaign, source or NOT_SET_LABEL)
        basis["trial_attribution"] += 1

    return mapping, dict(basis)


def _live_payment_clauses() -> list[Any]:
    provider = func.lower(func.coalesce(Payment.provider, ""))
    identifier = func.lower(func.coalesce(Payment.provider_payment_id, ""))
    clauses: list[Any] = [~identifier.like("test%")]
    for marker in ("test", "sandbox", "mock"):
        clauses.append(~provider.like(f"%{marker}%"))
    return clauses


def _live_refund_clauses() -> list[Any]:
    provider = func.lower(func.coalesce(PaymentRefund.provider, ""))
    identifier = func.lower(func.coalesce(PaymentRefund.provider_refund_id, ""))
    clauses: list[Any] = [
        ~identifier.like("test%"),
        ~provider.like("%test%"),
        ~provider.like("%sandbox%"),
        ~provider.like("%mock%"),
    ]
    return clauses


def _new_bucket() -> dict[str, Any]:
    return {
        "cost_sources": set(),
        "acquisition_sources": set(),
        "cost_entry_count": 0,
        "spend_minor": 0,
        "signups": set(),
        "paid": set(),
        "revenue_minor": 0,
        "cost_entries_extending_outside_range": 0,
        "spend_minor_entries_extending_outside_range": 0,
    }


async def _available_currencies(db: AsyncSession, *, default: str) -> list[str]:
    cost_values = {
        str(value).upper()
        for (value,) in (
            await db.execute(select(CampaignCost.currency).distinct().limit(50))
        ).all()
        if value
    }
    payment_values = {
        str(value).upper()
        for (value,) in (
            await db.execute(
                select(func.upper(func.coalesce(Payment.currency, default)))
                .distinct()
                .limit(50)
            )
        ).all()
        if value
    }
    values = {default, _default_currency(), "INR"}
    for value in cost_values | payment_values:
        if value in CURRENCY_EXPONENTS:
            values.add(value)
    return sorted(values)


async def report(
    db: AsyncSession,
    *,
    days: int = 30,
    start_date: date | None = None,
    end_date: date | None = None,
    currency: str | None = None,
    include_internal: bool = False,
) -> dict[str, Any]:
    """Aggregate spend, first-touch signups, paid conversions and ROI."""

    start_at, end_at = resolve_period(
        days=days, start_date=start_date, end_date=end_date
    )
    report_currency = (
        normalize_currency(currency) if currency is not None else _default_currency()
    )
    assert report_currency is not None
    period_days = max(1, int(round((end_at - start_at).total_seconds() / 86_400)))
    period_months = period_days / 30.0
    start_day = start_at.date()
    end_day = (end_at - timedelta(days=1)).date()
    cohort = await cohort_context(db, include_internal=include_internal)
    available_currencies = await _available_currencies(db, default=report_currency)

    user_filter = exclude_internal_user(User.id, include_internal=include_internal)
    user_conditions = [User.created_at >= start_at, User.created_at < end_at]
    if user_filter is not None:
        user_conditions.append(user_filter)

    signup_rows = (
        await db.execute(
            select(User.id)
            .where(*user_conditions)
            .order_by(User.created_at.asc(), User.id.asc())
            .limit(MAX_COHORT_USERS + 1)
        )
    ).scalars().all()
    cohort_truncated = len(signup_rows) > MAX_COHORT_USERS
    signup_ids = [str(value) for value in signup_rows[:MAX_COHORT_USERS]]

    traffic_conditions = [UsageAnalytics.action == SIGNUP_ACTION, *user_conditions]
    if not include_internal:
        traffic_conditions.append(UsageAnalytics.is_test_event.is_(False))
    traffic_rows = (
        await db.execute(
            select(UsageAnalytics.user_id, UsageAnalytics.event_metadata)
            .join(User, User.id == UsageAnalytics.user_id)
            .where(*traffic_conditions)
            .order_by(UsageAnalytics.created_at.asc(), UsageAnalytics.id.asc())
            .limit(MAX_COHORT_USERS)
        )
    ).all()
    trial_rows = (
        await db.execute(
            select(
                TrialAttribution.user_id,
                TrialAttribution.acquisition_campaign,
                TrialAttribution.acquisition_source,
            )
            .join(User, User.id == TrialAttribution.user_id)
            .where(
                TrialAttribution.consent_granted.is_(True),
                *user_conditions,
            )
            .order_by(
                TrialAttribution.trial_started_at.asc(),
                TrialAttribution.created_at.asc(),
                TrialAttribution.id.asc(),
            )
            .limit(MAX_COHORT_USERS)
        )
    ).all()
    attribution_map, attribution_basis = _attribution_campaigns(
        signup_ids=signup_ids,
        traffic_rows=traffic_rows,
        trial_rows=trial_rows,
    )

    cost_conditions = [
        CampaignCost.currency == report_currency,
        CampaignCost.period_start <= end_day,
        CampaignCost.period_end >= start_day,
    ]
    cost_rows = (
        await db.execute(
            select(CampaignCost)
            .where(*cost_conditions)
            .order_by(CampaignCost.period_start.asc(), CampaignCost.id.asc())
            .limit(MAX_COST_ROWS + 1)
        )
    ).scalars().all()
    costs_truncated = len(cost_rows) > MAX_COST_ROWS
    cost_rows = cost_rows[:MAX_COST_ROWS]

    campaign_data: dict[str, dict[str, Any]] = {}
    total_spend_minor = 0
    total_outside_count = 0
    total_outside_spend_minor = 0
    for cost in cost_rows:
        bucket = campaign_data.setdefault(cost.campaign, _new_bucket())
        amount = int(cost.spend_minor or 0)
        bucket["cost_entry_count"] += 1
        bucket["spend_minor"] += amount
        bucket["cost_sources"].add(cost.source or NOT_SET_LABEL)
        total_spend_minor += amount
        # Overlapping entries are counted in full; flag any whose period
        # extends before/after the selected range so clients do not difference
        # ranges as if they were prorated.
        if cost.period_start < start_day or cost.period_end > end_day:
            bucket["cost_entries_extending_outside_range"] += 1
            bucket["spend_minor_entries_extending_outside_range"] += amount
            total_outside_count += 1
            total_outside_spend_minor += amount

    # Every user in the signup cohort belongs to exactly one campaign bucket or
    # the explicit unattributed bucket; no campaign is inferred.
    campaign_for_user: dict[str, str | None] = {}
    for user_id in signup_ids:
        mapped = attribution_map.get(user_id)
        if mapped is not None:
            campaign_name, source_label = mapped
            bucket = campaign_data.setdefault(campaign_name, _new_bucket())
            bucket["signups"].add(user_id)
            bucket["acquisition_sources"].add(source_label)
            campaign_for_user[user_id] = campaign_name
        else:
            campaign_for_user[user_id] = None

    # Cohort-scoped payment queries (signup users created in range, payment or
    # refund created in range, same currency). Test/internal and provider test
    # rows are excluded using the same source-truth policy as Revenue.
    payment_base_conditions = [
        Payment.created_at >= start_at,
        Payment.created_at < end_at,
        func.upper(func.coalesce(Payment.currency, report_currency))
        == report_currency,
        *_live_payment_clauses(),
        *user_conditions,
    ]
    if not include_internal:
        internal_filter = exclude_internal_user(Payment.user_id, include_internal=False)
        if internal_filter is not None:
            payment_base_conditions.append(internal_filter)

    paid_users = {
        str(user_id)
        for (user_id,) in (
            await db.execute(
                select(Payment.user_id)
                .join(User, User.id == Payment.user_id)
                .where(
                    *payment_base_conditions,
                    Payment.status.in_(PAID_CONVERSION_PAYMENT_STATUSES),
                )
                .distinct()
            )
        ).all()
        if user_id is not None
    }

    gross_rows = (
        await db.execute(
            select(
                Payment.user_id,
                func.coalesce(func.sum(Payment.amount), 0),
            )
            .join(User, User.id == Payment.user_id)
            .where(
                *payment_base_conditions,
                Payment.status.in_(REVENUE_PAYMENT_STATUSES),
            )
            .group_by(Payment.user_id)
        )
    ).all()
    gross_by_user = {str(user_id): int(amount or 0) for user_id, amount in gross_rows}

    refund_rows = (
        await db.execute(
            select(
                Payment.user_id,
                func.coalesce(func.sum(func.coalesce(PaymentRefund.amount, 0)), 0),
            )
            .join(Payment, Payment.id == PaymentRefund.payment_id)
            .join(User, User.id == Payment.user_id)
            .where(
                PaymentRefund.created_at >= start_at,
                PaymentRefund.created_at < end_at,
                PaymentRefund.status.in_(SETTLED_REFUND_STATUSES),
                func.upper(
                    func.coalesce(PaymentRefund.currency, Payment.currency, report_currency)
                )
                == report_currency,
                func.upper(func.coalesce(Payment.currency, report_currency))
                == report_currency,
                *_live_payment_clauses(),
                *_live_refund_clauses(),
                *user_conditions,
            )
            .group_by(Payment.user_id)
        )
    ).all()
    refunds_by_user = {str(user_id): int(amount or 0) for user_id, amount in refund_rows}

    unattributed_signups: set[str] = set()
    unattributed_paid: set[str] = set()
    unattributed_revenue_minor = 0

    for user_id in signup_ids:
        campaign_name = campaign_for_user.get(user_id)
        revenue_minor = int(gross_by_user.get(user_id, 0)) - int(
            refunds_by_user.get(user_id, 0)
        )
        if campaign_name is None:
            unattributed_signups.add(user_id)
            if user_id in paid_users:
                unattributed_paid.add(user_id)
            unattributed_revenue_minor += revenue_minor
            continue
        bucket = campaign_data[campaign_name]
        if user_id in paid_users:
            bucket["paid"].add(user_id)
        bucket["revenue_minor"] += revenue_minor

    rows: list[dict[str, Any]] = []
    hidden_no_cost_campaigns = 0
    for campaign_name, bucket in campaign_data.items():
        signup_count = len(bucket["signups"])
        if bucket["cost_entry_count"] == 0 and 0 < signup_count < MIN_COHORT_SIZE:
            # A campaign known only from a tiny organic/no-cost signup cohort
            # must not expose its label or acquisition sources at all (this
            # mirrors the traffic-source report dropping small groups). The
            # hidden row still forces totals suppression below.
            hidden_no_cost_campaigns += 1
            continue
        rows.append(
            _campaign_row(
                campaign=campaign_name,
                cost_sources=bucket["cost_sources"],
                acquisition_sources=bucket["acquisition_sources"],
                cost_entry_count=bucket["cost_entry_count"],
                spend_minor=bucket["spend_minor"],
                currency=report_currency,
                attributed_signups=signup_count,
                paid_conversions=len(bucket["paid"]),
                revenue_minor=bucket["revenue_minor"],
                period_months=period_months,
                cost_entries_extending_outside_range=bucket[
                    "cost_entries_extending_outside_range"
                ],
                spend_minor_entries_extending_outside_range=bucket[
                    "spend_minor_entries_extending_outside_range"
                ],
            )
        )
    rows.sort(
        key=lambda row: (
            -int(row["spend_minor"]),
            -(row["attributed_signups"] or 0),
            row["campaign"],
        )
    )
    rows_truncated_count = max(0, len(rows) - MAX_CAMPAIGN_ROWS)
    rows = rows[:MAX_CAMPAIGN_ROWS]

    unattributed = _unattributed_row(
        currency=report_currency,
        signups=len(unattributed_signups),
        paid_conversions=len(unattributed_paid),
        revenue_minor=unattributed_revenue_minor,
    )

    suppressed_campaigns = hidden_no_cost_campaigns + sum(
        1 for row in rows if row["suppressed"]
    )
    any_suppression = (
        suppressed_campaigns > 0
        or unattributed["suppressed"]
        or rows_truncated_count > 0
        or cohort_truncated
        or costs_truncated
    )

    outside_range_fields = {
        "cost_entries_extending_outside_range": total_outside_count,
        "spend_minor_entries_extending_outside_range": total_outside_spend_minor,
    }
    if any_suppression:
        totals: dict[str, Any] = {
            "spend_minor": total_spend_minor,
            "currency": report_currency,
            **outside_range_fields,
            "attributed_signups": None,
            "paid_conversions": None,
            "revenue_minor": None,
            "cac_minor": None,
            "roas": None,
            "payback_months": None,
            "suppressed": True,
            "suppressed_cells": list(_USER_CELL_KEYS),
        }
    else:
        total_signups = sum(len(bucket["signups"]) for bucket in campaign_data.values())
        total_paid = sum(len(bucket["paid"]) for bucket in campaign_data.values())
        total_revenue = sum(
            int(bucket["revenue_minor"]) for bucket in campaign_data.values()
        )
        totals = {
            "spend_minor": total_spend_minor,
            "currency": report_currency,
            **outside_range_fields,
            "attributed_signups": total_signups,
            "paid_conversions": total_paid,
            "revenue_minor": total_revenue,
            **_ratios(
                spend_minor=total_spend_minor,
                paid_conversions=total_paid,
                revenue_minor=total_revenue,
                period_months=period_months,
            ),
            "suppressed": False,
            "suppressed_cells": [],
        }

    definitions = {
        "attribution_model": FIRST_TOUCH_MODEL,
        "multi_touch": MULTI_TOUCH_STATUS,
        "cohort": (
            "Users created inside the selected UTC [start, end) range. Payments "
            "and refunds are restricted to the same range for that signup cohort."
        ),
        "spend": (
            "Cost entries in the report currency whose period overlaps the range "
            "are included in full without day-level proration; entries in other "
            "currencies are excluded. Entries whose period extends outside the "
            "range are flagged with counts and full spend."
        ),
        "currency": (
            f"All monetary cells are {report_currency} minor units (exponent "
            f"{currency_exponent(report_currency)}). No FX conversion is performed; "
            "mixed-currency spend/revenue is never summed."
        ),
        "revenue": (
            "Net revenue = settled payments (paid/captured/succeeded/"
            "partially_refunded) minus succeeded refunds attributed to the refund "
            "date, in the report currency. Taxes, fees, chargebacks, and COGS are "
            "not adjusted."
        ),
        "paid_conversions": (
            "Distinct signup-cohort users with at least one settled payment in the "
            "range (fully refunded payments are not a retained paid conversion)."
        ),
        "cac": (
            "CAC = spend / paid conversions in the same currency. CAC is None "
            "when no spend is recorded for the cohort or total (never 0.00)."
        ),
        "roas": "ROAS = net revenue / spend in the same currency (not causal lift).",
        "payback": (
            "Payback months = spend / average monthly net revenue in the selected "
            "range. Revenue-only run-rate, no gross margin, discounting, or "
            "seasonality adjustment."
        ),
        "suppression": (
            "Cells for cohorts with 1-4 attributed signups, 1-4 paid conversions, "
            "or a 1-4 inferred non-payer complement (signups - paid) are suppressed "
            "(None); zero is shown. Campaigns with no cost entry and 1-4 signups are "
            "dropped without exposing their label or sources. Totals are hidden "
            "whenever any row is suppressed or dropped."
        ),
        "attribution": (
            "First-touch only: server-stored allowlisted traffic_signup metadata or "
            "a consent-gated trial_attributions first-touch row. A signup record "
            "without utm_campaign settles that user as unattributed; the earliest "
            "consented trial settles the user even without a campaign and later "
            "rows are never substituted. Missing campaign labels stay unattributed; "
            "no campaign is guessed from source, notes, or free text. Multi-touch "
            "allocation is not inferred."
        ),
    }

    return {
        "period": {
            "start": start_at.isoformat(),
            "end": end_at.isoformat(),
            "start_date": start_day.isoformat(),
            "end_date": end_day.isoformat(),
            "days": round((end_at - start_at).total_seconds() / 86_400, 2),
        },
        "currency": report_currency,
        "currency_exponent": currency_exponent(report_currency),
        "currency_exponents": {
            code: currency_exponent(code) for code in available_currencies
        },
        "available_currencies": available_currencies,
        "minimum_cohort_size": MIN_COHORT_SIZE,
        "cohort": cohort,
        "attribution": {
            "model": FIRST_TOUCH_MODEL,
            "multi_touch": MULTI_TOUCH_STATUS,
            "label": "First-touch only; multi-touch not inferred",
            "bases": sorted(attribution_basis),
            "note": (
                "Only consented, server-stored first-touch landing labels are "
                "joined. Later touches are not linked to accounts and no "
                "multi-touch allocation model is applied."
            ),
        },
        "definitions": definitions,
        "caveats": [
            (
                "Attribution is correlational first-touch, not causal lift or "
                "incrementality; do not claim causal ROI from these rows."
            ),
            (
                f"No currency conversion: only {report_currency} cost entries and "
                "payments are included; spend and revenue in other currencies are "
                "excluded."
            ),
            (
                "Spend entries overlapping the range are included in full (no "
                "proration). Amounts are as recorded: taxes, fees, chargebacks, and "
                "gross margin are not normalized."
            ),
            (
                "Range differencing is not valid: entries whose period extends "
                "outside the selected range are included in full and flagged in "
                "range_overlap / cost_entries_extending_outside_range, so "
                "subtracting adjacent reports does not yield period spend."
            ),
            (
                "Multi-touch journeys are not tracked or allocated; users without a "
                "consented first-touch utm_campaign are labelled unattributed. A "
                "signup record without a campaign settles that user rather than "
                "falling through to a later trial."
            ),
        ],
        "range_overlap": {
            "cost_entries_extending_outside_range": total_outside_count,
            "spend_minor_entries_extending_outside_range": total_outside_spend_minor,
            "note": (
                "Cost entries overlapping the range are included in full without "
                "proration; entries whose period extends outside the range are "
                "flagged and range totals must not be differenced."
            ),
        },
        "cost_entries_extending_outside_range": total_outside_count,
        "spend_minor_entries_extending_outside_range": total_outside_spend_minor,
        "totals": totals,
        "rows": rows,
        "unattributed": unattributed,
        "suppressed": {
            "campaigns": suppressed_campaigns,
            "unattributed": 1 if unattributed["suppressed"] else 0,
            "total": suppressed_campaigns + (1 if unattributed["suppressed"] else 0),
            "totals_hidden": bool(any_suppression),
        },
        "truncated": {
            "campaigns": rows_truncated_count,
            "cohort_users": cohort_truncated,
            "cost_entries": costs_truncated,
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


__all__ = [
    "AUDIT_ACTION_CREATED",
    "AUDIT_ACTION_DELETED",
    "AUDIT_ACTION_IMPORTED",
    "AUDIT_ACTION_UPDATED",
    "CURRENCY_EXPONENTS",
    "CampaignCostConflict",
    "FIRST_TOUCH_MODEL",
    "MAX_IMPORT_ROWS",
    "MIN_COHORT_SIZE",
    "MULTI_TOUCH_STATUS",
    "NOT_SET_LABEL",
    "UNATTRIBUTED_LABEL",
    "create_entry",
    "currency_exponent",
    "delete_entry",
    "import_entries",
    "is_supported_currency",
    "list_entries",
    "normalize_currency",
    "normalize_entry_payload",
    "normalize_label",
    "normalize_notes",
    "normalize_period",
    "normalize_spend_minor",
    "report",
    "serialize_entry",
    "update_entry",
]
