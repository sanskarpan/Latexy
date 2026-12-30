"""Admin revenue breakdown by billing country, currency and payment method.

Aggregate-only: every query returns grouped totals and distinct paying-user
counts. Raw provider payment identifiers, customer identifiers, emails, card
data and payloads are never selected or rendered. Small cohorts are suppressed
at the displayed-row level (fewer than five distinct paying users), with
complementary suppression for residual/subtotal isolation and withheld
filtered totals; unfiltered per-currency totals remain reconcilable with
``/admin/billing/summary``.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..database import models
from .admin_export_service import safe_csv_cell
from .admin_revenue_service import (
    _as_utc,
    _payment_filters,
    _refund_filters,
    revenue_analytics,
)
from .analytics_definitions import utc_day_window
from .client_environment import normalize_country_code

Payment = models.Payment
PaymentRefund = models.PaymentRefund

MIN_COHORT = 5
UNKNOWN_COUNTRY = "unknown"
PAYMENT_METHODS: tuple[str, ...] = (
    "card",
    "upi",
    "netbanking",
    "wallet",
    "bank_transfer",
    "other",
    "unknown",
)
PAYMENT_METHOD_LABELS = {
    "card": "Card",
    "upi": "UPI",
    "netbanking": "Net banking",
    "wallet": "Wallet",
    "bank_transfer": "Bank transfer",
    "other": "Other",
    "unknown": "Unknown",
}
COUNTRY_LABELS = {UNKNOWN_COUNTRY: "Unknown country"}

CSV_COLUMNS = (
    "row_type",
    "key",
    "value",
    "country",
    "currency",
    "payment_method",
    "gross_minor",
    "refunds_minor",
    "net_minor",
    "payments_count",
    "refunds_count",
    "distinct_payers",
    "suppressed",
    "note",
)

CAVEATS = (
    "Provider payment totals are reported as captured and may be tax-inclusive or "
    "tax-exclusive according to the plan's configured tax basis; taxes are not recomputed.",
    "Currencies are reported separately in their stored minor units and are never summed, "
    "converted or combined across currencies; no foreign-exchange conversion is applied.",
    "Minor-unit exponents vary by currency; amounts are not always divided by 100 and this "
    "view does not apply currency-specific decimal exponents.",
    "Country comes only from the provider payment billing country field. Legacy or missing "
    "payments are shown as Unknown country; no country is inferred from IP address, name or email.",
    "Chargebacks and disputes are not allocated to country, currency or payment-method rows; "
    "they remain unallocated in this breakdown.",
    "Rows with fewer than five distinct paying users are suppressed with complementary "
    "suppression; filtered totals below five payers and any residual that would isolate "
    "a small cohort are withheld.",
)


def normalize_payment_method(value: Any) -> str:
    """Map any stored provider label into the fixed method allowlist."""
    if value is None:
        return "unknown"
    raw = str(value).strip().lower()
    if not raw:
        return "unknown"
    normalized = "_".join(part for part in re.split(r"[^a-z0-9]+", raw) if part)
    if normalized in PAYMENT_METHODS:
        return normalized
    aliases = {
        "credit": "card",
        "debit": "card",
        "credit_card": "card",
        "debit_card": "card",
        "visa": "card",
        "mastercard": "card",
        "amex": "card",
        "rupay": "card",
        "net_banking": "netbanking",
        "internet_banking": "netbanking",
        "bank_transfer": "bank_transfer",
        "banktransfer": "bank_transfer",
        "wire": "bank_transfer",
        "wire_transfer": "bank_transfer",
        "ach": "bank_transfer",
        "sepa": "bank_transfer",
        "neft": "bank_transfer",
        "imps": "bank_transfer",
        "rtgs": "bank_transfer",
        "e_wallet": "wallet",
        "ewallet": "wallet",
        "apple_pay": "wallet",
        "google_pay": "wallet",
        "paypal": "wallet",
        "paytm": "wallet",
        "phonepe": "wallet",
    }
    if normalized in aliases:
        return aliases[normalized]
    if "upi" in normalized:
        return "upi"
    if "netbanking" in normalized or "net_banking" in normalized:
        return "netbanking"
    if "card" in normalized:
        return "card"
    if "wallet" in normalized:
        return "wallet"
    if "bank_transfer" in normalized or "banktransfer" in normalized:
        return "bank_transfer"
    return "other"


def normalize_method_filter(value: str | None) -> str | None:
    if value is None:
        return None
    raw = str(value).strip().lower()
    if not raw:
        return None
    if raw not in PAYMENT_METHODS:
        raise ValueError(
            "payment_method must be one of: card, upi, netbanking, wallet, "
            "bank_transfer, other, unknown"
        )
    return raw


def normalize_country_filter(value: str | None) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.lower() == UNKNOWN_COUNTRY:
        return UNKNOWN_COUNTRY
    code = normalize_country_code(raw)
    if code is None:
        raise ValueError("country must be 'unknown' or an ISO 3166-1 alpha-2 code")
    return code


def normalize_currency_filter(value: str | None) -> str | None:
    if value is None:
        return None
    raw = str(value).strip().upper()
    if not raw:
        return None
    if len(raw) != 3 or not raw.isalpha():
        raise ValueError("Currency must be a three-letter ISO code")
    return raw


def _country_bucket(value: Any) -> str:
    return normalize_country_code(value) or UNKNOWN_COUNTRY


def _country_label(country: str) -> str:
    return COUNTRY_LABELS.get(country, country)


def _empty_cell() -> dict[str, Any]:
    return {
        "gross_minor": 0,
        "refunds_minor": 0,
        "payments_count": 0,
        "refunds_count": 0,
        "users": set(),
    }


def _suppressed_view(labels: dict[str, Any]) -> dict[str, Any]:
    return {
        **labels,
        "gross_minor": None,
        "refunds_minor": None,
        "net_minor": None,
        "payments_count": None,
        "refunds_count": None,
        "distinct_payers": None,
        "suppressed": True,
    }


def _visible_view(labels: dict[str, Any], cell: dict[str, Any]) -> dict[str, Any]:
    gross = int(cell["gross_minor"])
    refunds = int(cell["refunds_minor"])
    return {
        **labels,
        "gross_minor": gross,
        "refunds_minor": refunds,
        "net_minor": gross - refunds,
        "payments_count": int(cell["payments_count"]),
        "refunds_count": int(cell["refunds_count"]),
        "distinct_payers": len(cell["users"]),
        "suppressed": False,
    }


def _aggregate_cells(
    cells: dict[tuple[str, str], dict[str, Any]],
    *,
    currency: str,
    group_key,
    labeler,
    hidden_cell_keys: set[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    grouped: dict[Any, dict[str, Any]] = {}
    for (country, method), cell in cells.items():
        key = group_key(country, method)
        bucket = grouped.setdefault(key, _empty_cell())
        bucket["gross_minor"] += int(cell["gross_minor"])
        bucket["refunds_minor"] += int(cell["refunds_minor"])
        bucket["payments_count"] += int(cell["payments_count"])
        bucket["refunds_count"] += int(cell["refunds_count"])
        bucket["users"].update(cell["users"])

    hidden_group_keys = {
        group_key(country, method)
        for country, method in (hidden_cell_keys or set())
    }
    hidden_groups = {
        key
        for key, bucket in grouped.items()
        if len(bucket["users"]) < MIN_COHORT or key in hidden_group_keys
    }
    if len(hidden_groups) == 1:
        visible_groups = [key for key in grouped if key not in hidden_groups]
        if visible_groups:
            smallest = min(
                visible_groups,
                key=lambda key: (
                    len(grouped[key]["users"]),
                    -(
                        int(grouped[key]["gross_minor"])
                        - int(grouped[key]["refunds_minor"])
                    ),
                    str(key),
                ),
            )
            hidden_groups.add(smallest)

    rows: list[dict[str, Any]] = []
    for key, bucket in grouped.items():
        labels = {"currency": currency, **labeler(key)}
        if key in hidden_groups:
            rows.append(_suppressed_view(labels))
        else:
            rows.append(_visible_view(labels, bucket))
    rows.sort(
        key=lambda row: (
            row["suppressed"],
            -(row["net_minor"] if row["net_minor"] is not None else 0),
            str(row.get("country", "")),
            str(row.get("payment_method", "")),
        )
    )
    return rows


def _candidate_currency_query(period_start: datetime, period_end: datetime):
    payment_currencies = (
        select(func.upper(func.coalesce(Payment.currency, "")))
        .where(Payment.created_at >= period_start, Payment.created_at <= period_end)
        .distinct()
    )
    refund_currencies = (
        select(
            func.upper(
                func.coalesce(
                    func.nullif(PaymentRefund.currency, ""),
                    func.nullif(Payment.currency, ""),
                    "",
                )
            )
        )
        .select_from(PaymentRefund)
        .join(Payment, Payment.id == PaymentRefund.payment_id)
        .where(
            PaymentRefund.created_at >= period_start,
            PaymentRefund.created_at <= period_end,
        )
        .distinct()
    )
    return payment_currencies.union(refund_currencies)


class AdminRevenueBreakdownService:
    async def breakdown(
        self,
        db: AsyncSession,
        *,
        days: int = 30,
        start: datetime | None = None,
        end: datetime | None = None,
        currency: str | None = None,
        country: str | None = None,
        payment_method: str | None = None,
        include_internal: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(days, int) or isinstance(days, bool) or days < 1 or days > 365:
            raise ValueError("days must be between 1 and 365")
        currency_filter = normalize_currency_filter(currency)
        country_filter = normalize_country_filter(country)
        method_filter = normalize_method_filter(payment_method)

        now = datetime.now(timezone.utc)
        period_start: datetime
        period_end: datetime
        if start is None and end is None:
            _start_day, _end_day, period_start, period_end, period_days = utc_day_window(
                days, now=now
            )
        else:
            period_end = _as_utc(end) or now
            period_start = _as_utc(start) or (period_end - timedelta(days=days))
            if start is not None and end is not None:
                window_seconds = max(0, int((period_end - period_start).total_seconds()))
                period_days = max(1, (window_seconds + 86_399) // 86_400)
            else:
                period_days = days
        if period_start > period_end:
            raise ValueError("The revenue breakdown start must not be after the end")

        if currency_filter:
            currencies = [currency_filter]
        else:
            candidate_rows = (await db.execute(
                _candidate_currency_query(period_start, period_end)
            )).scalars().all()
            currencies = sorted({
                str(value).strip().upper()
                for value in candidate_rows
                if value and str(value).strip().isalpha() and len(str(value).strip()) == 3
            })
            null_currency = await db.scalar(
                select(Payment.id)
                .where(
                    Payment.created_at >= period_start,
                    Payment.created_at <= period_end,
                    Payment.currency.is_(None),
                )
                .limit(1)
            )
            if null_currency is None:
                null_currency = await db.scalar(
                    select(PaymentRefund.id)
                    .select_from(PaymentRefund)
                    .join(Payment, Payment.id == PaymentRefund.payment_id)
                    .where(
                        PaymentRefund.created_at >= period_start,
                        PaymentRefund.created_at <= period_end,
                        func.nullif(func.trim(PaymentRefund.currency), "").is_(None),
                        func.nullif(func.trim(Payment.currency), "").is_(None),
                    )
                    .limit(1)
                )
            if null_currency is not None:
                fallback = str(settings.BILLING_CURRENCY or "INR").strip().upper()
                if len(fallback) == 3 and fallback.isalpha() and fallback not in currencies:
                    currencies.append(fallback)
                    currencies.sort()

        by_currency: list[dict[str, Any]] = []
        by_country: list[dict[str, Any]] = []
        by_payment_method: list[dict[str, Any]] = []
        rows: list[dict[str, Any]] = []
        residuals: list[dict[str, Any]] = []
        suppressed_total = 0

        for item_currency in currencies:
            payment_groups = (await db.execute(
                select(
                    Payment.billing_country,
                    Payment.payment_method,
                    Payment.user_id,
                    func.count(Payment.id),
                    func.coalesce(func.sum(Payment.amount), 0),
                )
                .where(
                    *_payment_filters(
                        period_start,
                        period_end,
                        item_currency,
                        include_internal=include_internal,
                    )
                )
                .group_by(Payment.billing_country, Payment.payment_method, Payment.user_id)
            )).all()
            refund_groups = (await db.execute(
                select(
                    Payment.billing_country,
                    Payment.payment_method,
                    Payment.user_id,
                    func.count(PaymentRefund.id),
                    func.coalesce(func.sum(func.coalesce(PaymentRefund.amount, 0)), 0),
                )
                .join(Payment, Payment.id == PaymentRefund.payment_id)
                .where(
                    *_refund_filters(
                        period_start,
                        period_end,
                        item_currency,
                        status="succeeded",
                        include_internal=include_internal,
                    )
                )
                .group_by(Payment.billing_country, Payment.payment_method, Payment.user_id)
            )).all()

            cells: dict[tuple[str, str], dict[str, Any]] = {}
            for country_raw, method_raw, user_id, count, amount in payment_groups:
                bucket_country = _country_bucket(country_raw)
                bucket_method = normalize_payment_method(method_raw)
                if country_filter is not None and bucket_country != country_filter:
                    continue
                if method_filter is not None and bucket_method != method_filter:
                    continue
                cell = cells.setdefault((bucket_country, bucket_method), _empty_cell())
                cell["gross_minor"] += int(amount or 0)
                cell["payments_count"] += int(count or 0)
                if user_id is not None:
                    cell["users"].add(str(user_id))
            for country_raw, method_raw, user_id, count, amount in refund_groups:
                bucket_country = _country_bucket(country_raw)
                bucket_method = normalize_payment_method(method_raw)
                if country_filter is not None and bucket_country != country_filter:
                    continue
                if method_filter is not None and bucket_method != method_filter:
                    continue
                cell = cells.setdefault((bucket_country, bucket_method), _empty_cell())
                cell["refunds_minor"] += int(amount or 0)
                cell["refunds_count"] += int(count or 0)
                if user_id is not None:
                    cell["users"].add(str(user_id))

            if not cells and currency_filter is None:
                continue

            total_gross = sum(int(cell["gross_minor"]) for cell in cells.values())
            total_refunds = sum(int(cell["refunds_minor"]) for cell in cells.values())
            total_net = total_gross - total_refunds
            total_users: set[str] = set()
            for cell in cells.values():
                total_users.update(cell["users"])

            any_filter = bool(
                currency_filter is not None
                or country_filter is not None
                or method_filter is not None
            )
            totals_suppressed = any_filter and len(total_users) < MIN_COHORT

            hidden_cell_keys = {
                key
                for key, cell in cells.items()
                if len(cell["users"]) < MIN_COHORT
            }
            if len(hidden_cell_keys) == 1:
                visible_cell_keys = [key for key in cells if key not in hidden_cell_keys]
                if visible_cell_keys:
                    smallest = min(
                        visible_cell_keys,
                        key=lambda key: (
                            len(cells[key]["users"]),
                            -(
                                int(cells[key]["gross_minor"])
                                - int(cells[key]["refunds_minor"])
                            ),
                            key,
                        ),
                    )
                    hidden_cell_keys.add(smallest)

            currency_rows: list[dict[str, Any]] = []
            visible_gross = visible_refunds = 0
            suppressed_gross = suppressed_refunds = 0
            suppressed_payments_count = suppressed_refunds_count = 0
            suppressed_rows = len(hidden_cell_keys)
            for (bucket_country, bucket_method), cell in cells.items():
                labels = {
                    "country": bucket_country,
                    "country_label": _country_label(bucket_country),
                    "currency": item_currency,
                    "payment_method": bucket_method,
                    "payment_method_label": PAYMENT_METHOD_LABELS.get(bucket_method, "Other"),
                }
                if (bucket_country, bucket_method) in hidden_cell_keys:
                    currency_rows.append(_suppressed_view(labels))
                    suppressed_gross += int(cell["gross_minor"])
                    suppressed_refunds += int(cell["refunds_minor"])
                    suppressed_payments_count += int(cell["payments_count"])
                    suppressed_refunds_count += int(cell["refunds_count"])
                else:
                    view = _visible_view(labels, cell)
                    currency_rows.append(view)
                    visible_gross += int(view["gross_minor"])
                    visible_refunds += int(view["refunds_minor"])
            currency_rows.sort(
                key=lambda row: (
                    row["suppressed"],
                    -(row["net_minor"] if row["net_minor"] is not None else 0),
                    row["country"],
                    row["payment_method"],
                )
            )
            rows.extend(currency_rows)
            suppressed_net = suppressed_gross - suppressed_refunds
            suppressed_total += suppressed_rows
            residual_withheld = totals_suppressed or (
                0 < suppressed_rows < 2
            )
            residual = {
                "currency": item_currency,
                "suppressed_rows": suppressed_rows,
                "suppressed_gross_minor": None if residual_withheld else suppressed_gross,
                "suppressed_refunds_minor": None if residual_withheld else suppressed_refunds,
                "suppressed_net_minor": None if residual_withheld else suppressed_net,
                "suppressed_payments_count": (
                    None if residual_withheld else suppressed_payments_count
                ),
                "suppressed_refunds_count": (
                    None if residual_withheld else suppressed_refunds_count
                ),
                "residual_suppressed": residual_withheld,
            }
            residuals.append(residual)
            if totals_suppressed:
                by_currency.append({
                    "currency": item_currency,
                    "gross_minor": None,
                    "refunds_minor": None,
                    "net_minor": None,
                    "payments_count": None,
                    "refunds_count": None,
                    "distinct_payers": None,
                    "visible_gross_minor": None,
                    "visible_refunds_minor": None,
                    "visible_net_minor": None,
                    "suppressed_rows": suppressed_rows,
                    "suppressed_gross_minor": None,
                    "suppressed_refunds_minor": None,
                    "suppressed_net_minor": None,
                    "suppressed_payments_count": None,
                    "suppressed_refunds_count": None,
                    "totals_suppressed": True,
                    "residual_suppressed": True,
                    "suppressed": True,
                })
            else:
                by_currency.append({
                    "currency": item_currency,
                    "gross_minor": total_gross,
                    "refunds_minor": total_refunds,
                    "net_minor": total_net,
                    "payments_count": sum(int(cell["payments_count"]) for cell in cells.values()),
                    "refunds_count": sum(int(cell["refunds_count"]) for cell in cells.values()),
                    "distinct_payers": len(total_users) if len(total_users) >= MIN_COHORT else None,
                    "visible_gross_minor": visible_gross,
                    "visible_refunds_minor": visible_refunds,
                    "visible_net_minor": visible_gross - visible_refunds,
                    "suppressed_rows": suppressed_rows,
                    "suppressed_gross_minor": residual["suppressed_gross_minor"],
                    "suppressed_refunds_minor": residual["suppressed_refunds_minor"],
                    "suppressed_net_minor": residual["suppressed_net_minor"],
                    "suppressed_payments_count": residual["suppressed_payments_count"],
                    "suppressed_refunds_count": residual["suppressed_refunds_count"],
                    "totals_suppressed": False,
                    "residual_suppressed": residual_withheld,
                    "suppressed": bool(hidden_cell_keys),
                })
            by_country.extend(_aggregate_cells(
                cells,
                currency=item_currency,
                group_key=lambda bucket_country, _method: bucket_country,
                labeler=lambda bucket_country: {
                    "country": bucket_country,
                    "country_label": _country_label(bucket_country),
                },
                hidden_cell_keys=hidden_cell_keys,
            ))
            by_payment_method.extend(_aggregate_cells(
                cells,
                currency=item_currency,
                group_key=lambda _country, bucket_method: bucket_method,
                labeler=lambda bucket_method: {
                    "payment_method": bucket_method,
                    "payment_method_label": PAYMENT_METHOD_LABELS.get(bucket_method, "Other"),
                },
                hidden_cell_keys=hidden_cell_keys,
            ))

        by_country.sort(key=lambda row: (row["currency"], row["suppressed"], str(row.get("country", ""))))
        by_payment_method.sort(
            key=lambda row: (row["currency"], row["suppressed"], str(row.get("payment_method", "")))
        )
        dimension_filtered = country_filter is not None or method_filter is not None
        reconciliation_rows: list[dict[str, Any]] = []
        suppressed_currencies: list[str] = []
        for item_currency in currencies:
            currency_summary = next(
                (item for item in by_currency if item["currency"] == item_currency), None
            )
            if currency_summary is None:
                continue
            if currency_summary.get("totals_suppressed"):
                suppressed_currencies.append(item_currency)
                reconciliation_rows.append({
                    "currency": item_currency,
                    "summary_supported": False,
                    "matched": None,
                    "summary_gross_minor": None,
                    "summary_refunds_minor": None,
                    "summary_net_minor": None,
                    "breakdown_gross_minor": None,
                    "breakdown_refunds_minor": None,
                    "breakdown_net_minor": None,
                    "gross_difference_minor": None,
                    "refunds_difference_minor": None,
                    "net_difference_minor": None,
                    "suppressed": True,
                    "note": (
                        "Filtered cohort has fewer than 5 distinct paying users; "
                        "totals and reconciliation values are withheld."
                    ),
                })
                continue
            breakdown_gross = int(currency_summary["gross_minor"])
            breakdown_refunds = int(currency_summary["refunds_minor"])
            breakdown_net = int(currency_summary["net_minor"])
            if dimension_filtered:
                reconciliation_rows.append({
                    "currency": item_currency,
                    "summary_supported": False,
                    "matched": None,
                    "summary_gross_minor": None,
                    "summary_refunds_minor": None,
                    "summary_net_minor": None,
                    "breakdown_gross_minor": breakdown_gross,
                    "breakdown_refunds_minor": breakdown_refunds,
                    "breakdown_net_minor": breakdown_net,
                    "gross_difference_minor": None,
                    "refunds_difference_minor": None,
                    "net_difference_minor": None,
                    "suppressed": False,
                    "note": (
                        "Country or payment_method filter is active; summary totals are "
                        "unfiltered and cannot be compared directly."
                    ),
                })
                continue
            analytics = await revenue_analytics(
                db,
                period_start=period_start,
                period_end=period_end,
                currency=item_currency,
                granularity="day",
                now=now,
                include_internal=include_internal,
            )
            summary_gross = int(analytics["gross_revenue_minor"])
            summary_refunds = int(analytics["refunded_minor"])
            summary_net = int(analytics["net_revenue_minor"])
            reconciliation_rows.append({
                "currency": item_currency,
                "summary_supported": True,
                "matched": (
                    breakdown_gross == summary_gross
                    and breakdown_refunds == summary_refunds
                    and breakdown_net == summary_net
                ),
                "summary_gross_minor": summary_gross,
                "summary_refunds_minor": summary_refunds,
                "summary_net_minor": summary_net,
                "breakdown_gross_minor": breakdown_gross,
                "breakdown_refunds_minor": breakdown_refunds,
                "breakdown_net_minor": breakdown_net,
                "gross_difference_minor": breakdown_gross - summary_gross,
                "refunds_difference_minor": breakdown_refunds - summary_refunds,
                "net_difference_minor": breakdown_net - summary_net,
                "suppressed": False,
                "note": None,
            })
        supported = [
            item["currency"]
            for item in reconciliation_rows
            if item["summary_supported"]
        ]
        unsupported = [
            item["currency"]
            for item in reconciliation_rows
            if not item["summary_supported"]
            and not item.get("suppressed")
        ]
        return {
            "generated_at": now.isoformat(),
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "filters": {
                "days": period_days,
                "start": period_start.isoformat(),
                "end": period_end.isoformat(),
                "currency": currency_filter,
                "country": country_filter,
                "payment_method": method_filter,
                "include_internal": bool(include_internal),
            },
            "minimum_cohort": MIN_COHORT,
            "suppressed": suppressed_total > 0,
            "suppression": {
                "minimum_cohort": MIN_COHORT,
                "applied": suppressed_total > 0 or bool(suppressed_currencies),
                "suppressed_rows": suppressed_total,
                "suppressed_currencies": suppressed_currencies,
                "rule": (
                    "Displayed rows, country/method subtotals and filtered totals "
                    "with fewer than 5 distinct paying users are withheld. "
                    "Complementary suppression hides the next-smallest visible row "
                    "when only one row/subtotal is withheld, and any country or "
                    "method containing a withheld row is withheld. Residuals are "
                    "withheld when only one cell is hidden or filtered totals are "
                    "withheld. Unfiltered currency totals reconcile with the "
                    "billing summary."
                ),
                "residuals": residuals,
            },
            "by_currency": by_currency,
            "by_country": by_country,
            "by_payment_method": by_payment_method,
            "rows": rows,
            "reconciliation": {
                "balanced": (
                    all(item["matched"] is True for item in reconciliation_rows)
                    if supported
                    else True
                ),
                "dimension_filtered": dimension_filtered,
                "basis": (
                    "Compared with /admin/billing/summary per currency when no country or "
                    "payment_method filter is applied; all totals include visible and "
                    "suppressed residual amounts."
                ),
                "supported_currencies": supported,
                "unsupported_currencies": unsupported,
                "suppressed_currencies": suppressed_currencies,
                "currencies": reconciliation_rows,
            },
            "caveats": list(CAVEATS),
        }

    def to_csv(self, result: dict[str, Any]) -> str:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")

        def write(values: Iterable[Any]) -> None:
            writer.writerow([safe_csv_cell(value) for value in values])

        write(CSV_COLUMNS)
        filters = result.get("filters") or {}

        def metadata(key: str, value: Any) -> None:
            write([
                "metadata", key, value, "", "", "", "", "", "", "", "", "", "", "",
            ])

        metadata("generated_at", result.get("generated_at"))
        metadata("period_start", result.get("period_start"))
        metadata("period_end", result.get("period_end"))
        metadata("days", filters.get("days"))
        metadata("currency", filters.get("currency") or "all")
        metadata("country", filters.get("country") or "all")
        metadata("payment_method", filters.get("payment_method") or "all")
        metadata(
            "include_internal",
            "true" if filters.get("include_internal") else "false",
        )
        metadata("minimum_cohort", result.get("minimum_cohort", MIN_COHORT))

        for currency in result.get("by_currency") or []:
            totals_suppressed = bool(currency.get("totals_suppressed"))
            residual_suppressed = bool(currency.get("residual_suppressed"))
            write([
                "summary",
                "",
                "",
                "",
                currency.get("currency"),
                "",
                currency.get("gross_minor"),
                currency.get("refunds_minor"),
                currency.get("net_minor"),
                currency.get("payments_count"),
                currency.get("refunds_count"),
                currency.get("distinct_payers")
                if currency.get("distinct_payers") is not None
                else "",
                "true" if totals_suppressed else "false",
                (
                    "Filtered cohort has fewer than 5 distinct paying users; "
                    "totals are withheld."
                    if totals_suppressed
                    else (
                        "Visible plus suppressed residual rows reconcile to this currency total; "
                        "the residual is withheld because it would isolate a small cohort."
                        if residual_suppressed
                        else "Visible plus suppressed residual rows reconcile to this currency total."
                    )
                ),
            ])

        for row in result.get("rows") or []:
            if row.get("suppressed"):
                continue
            write([
                "row",
                "",
                "",
                row.get("country"),
                row.get("currency"),
                row.get("payment_method"),
                row.get("gross_minor"),
                row.get("refunds_minor"),
                row.get("net_minor"),
                row.get("payments_count"),
                row.get("refunds_count"),
                row.get("distinct_payers"),
                "false",
                "Unknown country" if row.get("country") == UNKNOWN_COUNTRY else "",
            ])

        for residual in result.get("suppression", {}).get("residuals") or []:
            if not residual.get("suppressed_rows") or residual.get("residual_suppressed"):
                continue
            write([
                "suppressed_residual",
                "",
                "",
                "",
                residual.get("currency"),
                "",
                residual.get("suppressed_gross_minor"),
                residual.get("suppressed_refunds_minor"),
                residual.get("suppressed_net_minor"),
                residual.get("suppressed_payments_count"),
                residual.get("suppressed_refunds_count"),
                "",
                "true",
                (
                    f"{residual.get('suppressed_rows')} suppressed row(s) with fewer "
                    f"than {MIN_COHORT} distinct paying users."
                ),
            ])
        return buffer.getvalue()


admin_revenue_breakdown_service = AdminRevenueBreakdownService()
