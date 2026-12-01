"""Single source of truth for analytics/revenue definitions.

The admin Revenue tab, the Analytics tab, the daily rollup and the conversion
dashboards must answer the same question the same way. Before this module each
surface independently decided what "paid", "net revenue" or "active
subscription" meant, which is how the audit found ten paid conversions against a
``payments`` table with zero rows and refunds landing in different periods.

Everything here is deliberately declarative and aggregate-only:

* :data:`SETTLED_PAYMENT_STATUSES` is the one set of payment states that count as
  money collected.
* :data:`PAID_CONVERSION_PAYMENT_STATUSES` is the subset that still counts as a
  paid conversion (a fully refunded payment is revenue history, not a
  conversion).
* :data:`REFUND_ATTRIBUTION_POLICY` is ``refund_date``: a refund reduces the
  revenue of the period in which the refund happened, never retroactively the
  period of the original payment.
* :data:`MRR_SUBSCRIPTION_STATUSES` is the one set of subscription states that
  contribute contracted MRR. Past-due, paused, on-hold, trialing and cancelled
  rows are classified separately.
* The test/internal cohort is explicit on ``users.is_test_account``. Email
  classification only backfills the synthetic domains the audit used
  (``audit+*`` / ``@example.test``); fixture emails on ``@example.com`` are not
  silently reclassified.

No user id, email, document content, prompt or provider payload is returned by
any helper in this module.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Sequence

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import get_plan_config
from ..database import models

User = models.User
Payment = models.Payment
PaymentRefund = models.PaymentRefund
Subscription = models.Subscription

# --------------------------------------------------------------------------- #
# Time windows                                                                 #
# --------------------------------------------------------------------------- #

MAX_REPORT_DAYS = 365


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def utc_day_window(
    days: int, *, now: datetime | None = None
) -> tuple[date, date, datetime, datetime, int]:
    """Return the one ``days=N`` window every dashboard must share.

    The window is ``N`` inclusive UTC calendar days ending today. ``start_at``
    is midnight of the first day and ``end_at`` is midnight after the last day,
    so callers use a half-open ``[start_at, end_at)`` filter. This is the same
    definition the daily rollup writes, which is why a rolling ``now - N*24h``
    start must never be used for a days-based admin payload.
    """
    current = _as_utc(now) if now is not None else datetime.now(timezone.utc)
    period_days = max(1, min(int(days), MAX_REPORT_DAYS))
    end_day = current.date()
    start_day = end_day - timedelta(days=period_days - 1)
    start_at = datetime.combine(start_day, time.min, tzinfo=timezone.utc)
    end_at = datetime.combine(end_day + timedelta(days=1), time.min, tzinfo=timezone.utc)
    return start_day, end_day, start_at, end_at, period_days


def previous_utc_day_window(
    days: int, *, now: datetime | None = None
) -> tuple[date, date, datetime, datetime, int]:
    """Return the immediately preceding equal-length UTC calendar window."""
    start_day, _end_day, start_at, _end_at, period_days = utc_day_window(days, now=now)
    previous_end_day = start_day - timedelta(days=1)
    previous_start_day = previous_end_day - timedelta(days=period_days - 1)
    previous_start_at = datetime.combine(
        previous_start_day, time.min, tzinfo=timezone.utc
    )
    previous_end_at = datetime.combine(
        previous_end_day + timedelta(days=1), time.min, tzinfo=timezone.utc
    )
    return (
        previous_start_day,
        previous_end_day,
        previous_start_at,
        previous_end_at,
        period_days,
    )


# --------------------------------------------------------------------------- #
# Payments, revenue and refunds                                                #
# --------------------------------------------------------------------------- #

# Payment states that represent money actually collected at least once.
SETTLED_PAYMENT_STATUSES: tuple[str, ...] = (
    "paid",
    "captured",
    "succeeded",
    "partially_refunded",
)

# Gross revenue also keeps fully refunded payments because the refund is
# subtracted from the same refund-date bucket. Counting the payment and then
# subtracting the refund keeps gross and net independently auditable.
REVENUE_PAYMENT_STATUSES: tuple[str, ...] = SETTLED_PAYMENT_STATUSES + ("refunded",)

# A fully refunded payment is not a retained paid conversion.
PAID_CONVERSION_PAYMENT_STATUSES: tuple[str, ...] = SETTLED_PAYMENT_STATUSES

# Only succeeded refunds move money. Failed/pending attempts stay visible in
# the refund ledger but never change revenue.
SETTLED_REFUND_STATUSES: tuple[str, ...] = ("succeeded",)

# One policy for every dashboard. Refunds are attributed to the UTC timestamp of
# the refund event, not to the original payment.
REFUND_ATTRIBUTION_POLICY = "refund_date"
PAYMENT_STATUS_POLICY = (
    "settled = paid/captured/succeeded/partially_refunded; "
    "gross revenue also includes refunded because refunds are subtracted "
    "separately; failed/declined/cancelled/pending never count."
)

# --------------------------------------------------------------------------- #
# Subscriptions and MRR                                                        #
# --------------------------------------------------------------------------- #

# Only these states carry contracted recurring revenue. A past-due or paused
# subscription is still a risk/relationship signal but is not MRR.
MRR_SUBSCRIPTION_STATUSES: tuple[str, ...] = ("active", "cancel_scheduled")
NON_MRR_SUBSCRIPTION_STATUSES: tuple[str, ...] = (
    "past_due",
    "on_hold",
    "paused",
    "trialing",
    "cancelled",
    "expired",
    "failed",
    "refunded",
)

# A subscription with one of these states but no settled payment is a comp or
# an administrative grant. It is labelled separately and excluded from MRR.
COMPED_SUBSCRIPTION_STATUSES: tuple[str, ...] = ("active", "cancel_scheduled")


def plan_interval(plan_id: str | None) -> str:
    """Return the plan's billing interval (``week``/``month``/``year``/``lifetime``)."""
    config = get_plan_config(plan_id) or {}
    interval = str(config.get("interval") or "month").strip().lower()
    return interval if interval in {"week", "month", "year", "lifetime"} else "month"


def monthly_amount(plan_id: str | None, quoted_amount: int | None) -> int:
    """Normalize one subscription quote to a monthly minor-unit amount.

    Annual quotes are divided by 12, weekly quotes use 52/12 weeks per month,
    and lifetime purchases are excluded from MRR because they are not
    recurring. A provider quote wins over catalog pricing so discounts and
    grandfathering are reflected; the catalog's ``monthly_equivalent_price`` is
    the fallback for annual rows without a stored quote.
    """
    config = get_plan_config(plan_id) or {}
    interval = plan_interval(plan_id)
    if interval == "lifetime":
        return 0
    monthly_equivalent = config.get("monthly_equivalent_price")
    quoted = quoted_amount if type(quoted_amount) is int and quoted_amount >= 0 else None
    if quoted is not None and quoted > 0:
        amount = float(quoted)
    elif type(monthly_equivalent) is int:
        return max(0, int(monthly_equivalent))
    else:
        amount = float(config.get("price") or 0)
    if interval == "year":
        amount = amount / 12
    elif interval == "week":
        amount = amount * 52 / 12
    return max(0, int(round(amount)))


# --------------------------------------------------------------------------- #
# Internal / test cohort                                                       #
# --------------------------------------------------------------------------- #

# Synthetic domains used by the audit cohort and e2e provisioning. These are
# backfilled by Migration 0112; the column remains the authoritative flag so a
# product can mark any account without matching an email pattern.
INTERNAL_EMAIL_PATTERNS: tuple[str, ...] = (
    "audit+%",
    "%@example.test",
    "%@example.invalid",
    "%@latexy.test",
    "%@test.latexy.xyz",
)
_INTERNAL_EMAIL_DOMAINS: tuple[str, ...] = (
    "@example.test",
    "@example.invalid",
    "@latexy.test",
    "@test.latexy.xyz",
)


def classify_test_account(email: str | None, explicit: bool | None = None) -> bool:
    """Return whether an account belongs to the internal/test cohort.

    ``explicit`` (the persisted ``users.is_test_account`` value) always wins so
    a real customer cannot be excluded just because of an unusual address.
    """
    if explicit is not None:
        return bool(explicit)
    if not email:
        return False
    lowered = email.strip().lower()
    if not lowered:
        return False
    if lowered.startswith("audit+"):
        return True
    return any(lowered.endswith(domain) for domain in _INTERNAL_EMAIL_DOMAINS)


def internal_user_id_subquery() -> Select:
    """Select every user id explicitly flagged as internal/test traffic."""
    return (
        select(User.id)
        .where(User.is_test_account.is_(True))
        .correlate(None)
    )


def exclude_internal_user(user_id_column, *, include_internal: bool):
    """SQL predicate that drops internal accounts from a user-scoped aggregate.

    Anonymous rows (``user_id IS NULL``) stay in the live cohort; they are not
    attributable to a test account.
    """
    if include_internal:
        return None
    return or_(
        user_id_column.is_(None),
        ~user_id_column.in_(internal_user_id_subquery()),
    )


def exclude_internal_event(*, include_internal: bool):
    """SQL predicate for first-party events that carries the explicit flag."""
    if include_internal:
        return None
    return and_(
        models.UsageAnalytics.is_test_event.is_(False),
        or_(
            models.UsageAnalytics.user_id.is_(None),
            ~models.UsageAnalytics.user_id.in_(internal_user_id_subquery()),
        ),
    )


def exclude_internal_trial(*, include_internal: bool):
    """SQL predicate for device trials linked to an internal account.

    Anonymous, unlinked trials remain in the eligible denominator: they are real
    device traffic until an account links them.
    """
    if include_internal:
        return None
    attribution = models.TrialAttribution
    return ~(
        select(attribution.id)
        .where(
            attribution.trial_id == models.DeviceTrial.id,
            attribution.user_id.in_(internal_user_id_subquery()),
        )
        .correlate(None)
        .exists()
    )


async def test_account_count(db: AsyncSession) -> int:
    """Return the size of the internal/test cohort for the admin toggle label."""
    return int(
        (
            await db.execute(
                select(func.count(User.id)).where(User.is_test_account.is_(True))
            )
        ).scalar()
        or 0
    )


async def cohort_context(
    db: AsyncSession, *, include_internal: bool
) -> dict[str, Any]:
    """Describe the cohort filter applied to a KPI payload."""
    return {
        "include_test_accounts": bool(include_internal),
        "excluded_test_accounts": await test_account_count(db),
        "filter": (
            "all accounts"
            if include_internal
            else "internal/test accounts excluded (users.is_test_account = false)"
        ),
    }


def user_is_internal(user_id_column):
    """Positive predicate for an internal account (used to label, not drop)."""
    return user_id_column.in_(internal_user_id_subquery())


# --------------------------------------------------------------------------- #
# Shared aggregate helpers                                                     #
# --------------------------------------------------------------------------- #


def paid_user_ids_query(
    *, start: datetime, end: datetime, currency: str | None = None
) -> Select:
    """Distinct users with at least one settled payment in ``[start, end)``."""
    conditions = [
        Payment.created_at >= start,
        Payment.created_at < end,
        Payment.status.in_(PAID_CONVERSION_PAYMENT_STATUSES),
    ]
    if currency:
        conditions.append(func.upper(func.coalesce(Payment.currency, currency)) == currency)
    return select(Payment.user_id).where(and_(*conditions)).distinct()


def settled_payment_filters(
    *,
    start: datetime,
    end: datetime,
    currency: str | None = None,
) -> list[Any]:
    """Filters for gross revenue: settled payments inside the payment window."""
    filters: list[Any] = [
        Payment.created_at >= start,
        Payment.created_at <= end,
        Payment.status.in_(REVENUE_PAYMENT_STATUSES),
    ]
    if currency:
        filters.append(
            func.upper(func.coalesce(Payment.currency, currency)) == currency
        )
    return filters


def refund_filters(
    *,
    start: datetime,
    end: datetime,
    currency: str | None = None,
    statuses: Sequence[str] = SETTLED_REFUND_STATUSES,
) -> list[Any]:
    """Filters for refunds using the one refund-date attribution policy.

    The refund's own ``created_at`` selects the period. The original payment is
    joined only for currency/linkage checks, never to reassign the period.
    """
    filters: list[Any] = [
        PaymentRefund.created_at >= start,
        PaymentRefund.created_at <= end,
        PaymentRefund.status.in_(tuple(statuses)),
    ]
    if currency:
        filters.append(
            func.upper(
                func.coalesce(PaymentRefund.currency, Payment.currency, currency)
            )
            == currency
        )
        filters.append(
            func.upper(func.coalesce(Payment.currency, currency)) == currency
        )
    return filters


def refund_amount_expression():
    """Sum expression for a joined ``payment_refunds`` row."""
    return func.coalesce(func.sum(func.coalesce(PaymentRefund.amount, 0)), 0)


def payment_status_summary() -> dict[str, str]:
    """Human-readable policy block embedded in admin payloads."""
    return {
        "payment_status_policy": PAYMENT_STATUS_POLICY,
        "refund_attribution_policy": REFUND_ATTRIBUTION_POLICY,
        "settled_payment_statuses": ",".join(SETTLED_PAYMENT_STATUSES),
        "mrr_subscription_statuses": ",".join(MRR_SUBSCRIPTION_STATUSES),
    }


__all__ = [
    "COMPED_SUBSCRIPTION_STATUSES",
    "INTERNAL_EMAIL_PATTERNS",
    "MRR_SUBSCRIPTION_STATUSES",
    "MAX_REPORT_DAYS",
    "NON_MRR_SUBSCRIPTION_STATUSES",
    "PAID_CONVERSION_PAYMENT_STATUSES",
    "PAYMENT_STATUS_POLICY",
    "REFUND_ATTRIBUTION_POLICY",
    "REVENUE_PAYMENT_STATUSES",
    "SETTLED_PAYMENT_STATUSES",
    "SETTLED_REFUND_STATUSES",
    "classify_test_account",
    "cohort_context",
    "exclude_internal_event",
    "exclude_internal_trial",
    "exclude_internal_user",
    "internal_user_id_subquery",
    "monthly_amount",
    "paid_user_ids_query",
    "payment_status_summary",
    "plan_interval",
    "previous_utc_day_window",
    "refund_amount_expression",
    "refund_filters",
    "settled_payment_filters",
    "test_account_count",
    "user_is_internal",
    "utc_day_window",
]
