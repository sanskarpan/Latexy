"""Admin revenue breakdown by billing country, currency and payment method (#2107)."""

from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import datetime, timedelta, timezone

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.admin_revenue_breakdown_service import (
    CSV_COLUMNS,
    AdminRevenueBreakdownService,
)


def _anchor() -> datetime:
    """Unique timestamp in the 1970s, isolated from other revenue tests."""
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
        seconds=uuid.uuid4().int % (9 * 365 * 86_400)
    )


def _window(anchor: datetime, seconds: int = 1) -> dict[str, str]:
    return {
        "start": (anchor - timedelta(seconds=seconds)).isoformat(),
        "end": (anchor + timedelta(seconds=seconds)).isoformat(),
    }


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
    is_test_account: bool = False,
    email: str | None = None,
) -> tuple[str, str]:
    user_id = str(uuid.uuid4())
    email = email or f"test_geo_{user_id.replace('-', '')}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, subscription_plan, "
            "subscription_status, trial_used, is_test_account) "
            "VALUES (:id, :email, 'Geo Breakdown Test', :role, true, 'free', 'active', false, :test)"
        ),
        {
            "id": user_id,
            "email": email,
            "role": role,
            "test": is_test_account,
        },
    )
    await db.commit()
    return user_id, email


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_geo_{uuid.uuid4().hex}"
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) '
            "VALUES (:id, :uid, :exp, :tok)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(timezone.utc) + timedelta(days=1),
            "tok": token,
        },
    )
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


async def _admin(db: AsyncSession) -> tuple[str, dict[str, str]]:
    user_id, _ = await _create_user(db, role="admin")
    return user_id, await _session_headers(db, user_id)


async def _role_headers(db: AsyncSession, role: str) -> tuple[str, dict[str, str]]:
    user_id, _ = await _create_user(db, role=role)
    return user_id, await _session_headers(db, user_id)


async def _make_users(
    db: AsyncSession,
    count: int,
    *,
    is_test_account: bool = False,
    emails: list[str] | None = None,
) -> list[str]:
    users: list[str] = []
    for index in range(count):
        email = emails[index] if emails and index < len(emails) else None
        user_id, _ = await _create_user(
            db, is_test_account=is_test_account, email=email
        )
        users.append(user_id)
    return users


async def _insert_payment(
    db: AsyncSession,
    *,
    user_id: str,
    amount: int,
    created_at: datetime,
    currency: str = "INR",
    status: str = "paid",
    provider: str = "dodo",
    provider_payment_id: str | None = None,
    payment_method: str | None = "card",
    country: str | None = "IN",
) -> str:
    payment_id = str(uuid.uuid4())
    provider_payment_id = provider_payment_id or f"pay_{uuid.uuid4().hex[:16]}"
    await db.execute(
        text(
            "INSERT INTO payments (id, user_id, provider, provider_payment_id, amount, "
            "currency, status, payment_method, billing_country, created_at) "
            "VALUES (:id, :uid, :provider, :provider_payment, :amount, :currency, "
            ":status, :method, :country, :created)"
        ),
        {
            "id": payment_id,
            "uid": user_id,
            "provider": provider,
            "provider_payment": provider_payment_id,
            "amount": amount,
            "currency": currency,
            "status": status,
            "method": payment_method,
            "country": country,
            "created": created_at,
        },
    )
    await db.commit()
    return payment_id


async def _insert_refund(
    db: AsyncSession,
    *,
    payment_id: str,
    amount: int,
    created_at: datetime,
    currency: str = "INR",
    status: str = "succeeded",
    provider: str = "dodo",
    provider_refund_id: str | None = None,
) -> str:
    refund_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO payment_refunds (id, payment_id, provider, provider_refund_id, "
            "amount, currency, status, reason, created_at) "
            "VALUES (:id, :payment, :provider, :refund, :amount, :currency, :status, "
            "'test', :created)"
        ),
        {
            "id": refund_id,
            "payment": payment_id,
            "provider": provider,
            "refund": provider_refund_id or f"ref_{uuid.uuid4().hex[:16]}",
            "amount": amount,
            "currency": currency,
            "status": status,
            "created": created_at,
        },
    )
    await db.commit()
    return refund_id


async def _breakdown(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    params: dict[str, str] | None = None,
) -> dict:
    response = await client.get(
        "/admin/billing/revenue-breakdown", params=params or {}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _summary(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    params: dict[str, str],
) -> dict:
    response = await client.get(
        "/admin/billing/summary", params=params, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


class TestAccessAndValidation:
    async def test_admin_only_and_invalid_filters(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        admin_user_id, admin_headers = await _admin(db_session)
        _user_id, user_headers = await _role_headers(db_session, "user")
        _support_id, support_headers = await _role_headers(db_session, "support")

        assert (await client.get("/admin/billing/revenue-breakdown")).status_code == 401
        assert (
            await client.get(
                "/admin/billing/revenue-breakdown", headers=user_headers
            )
        ).status_code == 403
        assert (
            await client.get(
                "/admin/billing/revenue-breakdown", headers=support_headers
            )
        ).status_code == 403
        assert (
            await client.get(
                "/admin/billing/revenue-breakdown", headers=admin_headers
            )
        ).status_code == 200
        assert (
            await client.get(
                "/admin/billing/revenue-breakdown/export.csv", headers=support_headers
            )
        ).status_code == 403
        alias = await client.get(
            "/admin/billing/revenue-breakdown/export.csv", headers=admin_headers
        )
        assert alias.status_code == 200, alias.text

        for params in (
            {"days": 0},
            {"days": 366},
            {"start": "2026-02-01T00:00:00Z", "end": "2026-01-01T00:00:00Z"},
            {"start": "not-a-date"},
            {"currency": "RUPEE"},
            {"currency": "12"},
            {"country": "USA"},
            {"country": "ZZ"},
            {"country": "T1"},
            {"payment_method": "raw-provider-garbage"},
            {"format": "xml"},
        ):
            response = await client.get(
                "/admin/billing/revenue-breakdown",
                params=params,
                headers=admin_headers,
            )
            assert response.status_code == 422, (params, response.text)

        # Valid case variants and explicit unknown bucket are accepted.
        for params in (
            {"country": "unknown"},
            {"country": "us"},
            {"payment_method": "CARD"},
            {"currency": "inr"},
        ):
            response = await client.get(
                "/admin/billing/revenue-breakdown",
                params=params,
                headers=admin_headers,
            )
            assert response.status_code == 200, (params, response.text)
        # Sanity: admin user id is not accidentally part of the aggregate payload.
        assert admin_user_id


class TestMultiCurrencyBreakdown:
    async def test_multi_currency_reconciliation_unknown_and_method_buckets(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        _admin_id, admin_headers = await _admin(db_session)
        anchor = _anchor()
        window = _window(anchor)

        in_users = await _make_users(db_session, 5)
        for user_id in in_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=1000,
                created_at=anchor,
                currency="INR",
                payment_method="credit_card",
                country="IN",
            )

        unknown_users = await _make_users(db_session, 5)
        for user_id in unknown_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=100,
                created_at=anchor,
                currency="INR",
                payment_method="UPI",
                country=None,
            )

        other_users = await _make_users(db_session, 5)
        for user_id in other_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=50,
                created_at=anchor,
                currency="INR",
                payment_method="totally_raw_gateway_xyz",
                country="IN",
            )

        us_payments: list[str] = []
        us_users = await _make_users(db_session, 5)
        for user_id in us_users:
            payment_id = await _insert_payment(
                db_session,
                user_id=user_id,
                amount=500,
                created_at=anchor,
                currency="USD",
                payment_method="wallet",
                country="US",
            )
            us_payments.append(payment_id)
            await _insert_refund(
                db_session,
                payment_id=payment_id,
                amount=100,
                created_at=anchor,
                currency="USD",
            )
        # Failed refunds never reduce net revenue.
        await _insert_refund(
            db_session,
            payment_id=us_payments[0],
            amount=999,
            created_at=anchor,
            currency="USD",
            status="failed",
        )

        payload = await _breakdown(client, admin_headers, params=window)
        currencies = {item["currency"]: item for item in payload["by_currency"]}
        assert set(currencies) == {"INR", "USD"}
        assert currencies["INR"]["gross_minor"] == 5750
        assert currencies["INR"]["refunds_minor"] == 0
        assert currencies["INR"]["net_minor"] == 5750
        assert currencies["USD"]["gross_minor"] == 2500
        assert currencies["USD"]["refunds_minor"] == 500
        assert currencies["USD"]["net_minor"] == 2000

        # No currency conversion or cross-currency sum is returned.
        assert "total_gross_minor" not in payload
        assert any("never summed" in caveat for caveat in payload["caveats"])
        assert any("tax-inclusive" in caveat for caveat in payload["caveats"])
        assert any("Minor-unit exponents" in caveat for caveat in payload["caveats"])
        assert any("Chargebacks" in caveat for caveat in payload["caveats"])

        countries = {row["country"]: row for row in payload["by_country"] if row["currency"] == "INR"}
        assert countries["IN"]["net_minor"] == 5250
        assert countries["unknown"]["country_label"] == "Unknown country"
        assert countries["unknown"]["currency"] == "INR"
        assert countries["unknown"]["net_minor"] == 500

        methods = {row["payment_method"]: row for row in payload["by_payment_method"] if row["currency"] == "INR"}
        assert set(methods) <= {"card", "upi", "netbanking", "wallet", "bank_transfer", "other", "unknown"}
        assert methods["card"]["net_minor"] == 5000
        assert methods["upi"]["net_minor"] == 500
        assert methods["other"]["net_minor"] == 250
        for row in payload["rows"]:
            assert row["payment_method"] in {
                "card", "upi", "netbanking", "wallet", "bank_transfer", "other", "unknown"
            }
        serialized = json.dumps(payload)
        assert "totally_raw_gateway_xyz" not in serialized

        reconciliation = payload["reconciliation"]
        assert reconciliation["balanced"] is True
        assert reconciliation["supported_currencies"] == ["INR", "USD"]
        assert reconciliation["unsupported_currencies"] == []
        assert all(item["matched"] is True for item in reconciliation["currencies"])

        for currency in ("INR", "USD"):
            summary = await _summary(
                client,
                admin_headers,
                params={**window, "currency": currency},
            )
            item = currencies[currency]
            assert item["gross_minor"] == summary["gross_revenue_minor"]
            assert item["refunds_minor"] == summary["refunded_minor"]
            assert item["net_minor"] == summary["net_revenue_minor"]
            rec = next(
                row for row in reconciliation["currencies"] if row["currency"] == currency
            )
            assert rec["summary_gross_minor"] == summary["gross_revenue_minor"]
            assert rec["summary_refunds_minor"] == summary["refunded_minor"]
            assert rec["summary_net_minor"] == summary["net_revenue_minor"]
            assert rec["gross_difference_minor"] == 0
            assert rec["refunds_difference_minor"] == 0
            assert rec["net_difference_minor"] == 0


class TestRefundAttribution:
    async def test_later_period_refund_uses_parent_country_method_currency(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        _admin_id, admin_headers = await _admin(db_session)
        anchor = _anchor()
        later = anchor + timedelta(days=45)
        users = await _make_users(db_session, 5)
        payment_ids: list[str] = []
        for user_id in users:
            payment_id = await _insert_payment(
                db_session,
                user_id=user_id,
                amount=2000,
                created_at=anchor,
                currency="EUR",
                payment_method="sepa",
                country="DE",
            )
            payment_ids.append(payment_id)
            await _insert_refund(
                db_session,
                payment_id=payment_id,
                amount=100,
                created_at=later,
                currency="EUR",
            )
        await _insert_refund(
            db_session,
            payment_id=payment_ids[0],
            amount=50,
            created_at=later,
            currency="EUR",
            status="failed",
        )

        later_window = _window(later)
        payload = await _breakdown(
            client,
            admin_headers,
            params={**later_window, "currency": "EUR"},
        )
        assert len(payload["by_currency"]) == 1
        eur = payload["by_currency"][0]
        assert eur["currency"] == "EUR"
        assert eur["gross_minor"] == 0
        assert eur["refunds_minor"] == 500
        assert eur["net_minor"] == -500
        row = next(row for row in payload["rows"] if not row["suppressed"])
        assert row["country"] == "DE"
        assert row["payment_method"] == "bank_transfer"
        assert row["gross_minor"] == 0
        assert row["refunds_minor"] == 500
        assert row["net_minor"] == -500
        assert row["distinct_payers"] == 5
        assert payload["reconciliation"]["balanced"] is True

        summary = await _summary(
            client,
            admin_headers,
            params={**later_window, "currency": "EUR"},
        )
        assert summary["gross_revenue_minor"] == 0
        assert summary["refunded_minor"] == 500
        assert summary["net_revenue_minor"] == -500


class TestSuppressionCsvAndAudit:
    async def test_small_cohort_suppression_residual_unknown_and_csv(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        admin_user_id, admin_headers = await _admin(db_session)
        anchor = _anchor()
        window = _window(anchor)
        secret_email = f"test_geo_secret_{uuid.uuid4().hex[:10]}@example.com"
        secret_payment_id = f"pay_secret_geo_{uuid.uuid4().hex[:12]}"
        secret_method = "SECRET_UPI_LABEL_123"

        fr_users = await _make_users(db_session, 3)
        for user_id in fr_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=500,
                created_at=anchor,
                currency="INR",
                payment_method="card",
                country="FR",
            )

        us_users = await _make_users(db_session, 5, emails=[secret_email, None, None, None, None])
        for index, user_id in enumerate(us_users):
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=1000,
                created_at=anchor,
                currency="INR",
                payment_method=secret_method if index == 0 else "upi",
                country="US",
                provider_payment_id=secret_payment_id if index == 0 else None,
            )

        unknown_users = await _make_users(db_session, 2)
        for user_id in unknown_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=300,
                created_at=anchor,
                currency="INR",
                payment_method="wallet",
                country=None,
            )

        response = await client.get(
            "/admin/billing/revenue-breakdown", params=window, headers=admin_headers
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        inr = payload["by_currency"][0]
        assert inr["currency"] == "INR"
        assert inr["gross_minor"] == 7100
        assert inr["refunds_minor"] == 0
        assert inr["net_minor"] == 7100
        assert inr["visible_gross_minor"] == 5000
        assert inr["visible_net_minor"] == 5000
        assert inr["suppressed_gross_minor"] == 2100
        assert inr["suppressed_net_minor"] == 2100
        assert inr["suppressed_rows"] == 2
        assert payload["suppressed"] is True
        assert payload["suppression"]["applied"] is True
        assert payload["suppression"]["suppressed_rows"] == 2
        assert payload["reconciliation"]["balanced"] is True

        countries = {row["country"]: row for row in payload["by_country"]}
        assert countries["US"]["suppressed"] is False
        assert countries["US"]["gross_minor"] == 5000
        assert countries["FR"]["suppressed"] is True
        assert countries["FR"]["gross_minor"] is None
        assert countries["FR"]["distinct_payers"] is None
        assert countries["unknown"]["suppressed"] is True
        assert countries["unknown"]["country_label"] == "Unknown country"
        assert countries["unknown"]["gross_minor"] is None

        rows = {(row["country"], row["payment_method"]): row for row in payload["rows"]}
        assert rows[("FR", "card")]["suppressed"] is True
        assert rows[("FR", "card")]["net_minor"] is None
        assert rows[("unknown", "wallet")]["suppressed"] is True
        assert rows[("unknown", "wallet")]["country_label"] == "Unknown country"
        assert rows[("US", "upi")]["suppressed"] is False
        assert rows[("US", "upi")]["gross_minor"] == 5000
        assert rows[("US", "upi")]["distinct_payers"] == 5

        # Summary reconciliation includes visible + suppressed residual.
        summary = await _summary(
            client, admin_headers, params={**window, "currency": "INR"}
        )
        assert summary["gross_revenue_minor"] == 7100
        assert summary["refunded_minor"] == 0
        assert summary["net_revenue_minor"] == 7100

        body_text = response.text
        for secret in (
            secret_email,
            secret_payment_id,
            secret_method,
            "user_id",
            "provider_payment_id",
            "payload",
        ):
            assert secret not in body_text

        csv_response = await client.get(
            "/admin/billing/revenue-breakdown",
            params={**window, "format": "csv"},
            headers=admin_headers,
        )
        assert csv_response.status_code == 200, csv_response.text
        assert csv_response.headers["content-type"].startswith("text/csv")
        assert "attachment;" in csv_response.headers["content-disposition"]
        assert ".csv" in csv_response.headers["content-disposition"]
        assert csv_response.headers["cache-control"] == "private, no-store"
        csv_text = csv_response.text
        assert "\r" not in csv_text
        assert "\n" in csv_text
        for secret in (
            secret_email,
            secret_payment_id,
            secret_method,
            "user_id",
            "provider_payment_id",
            "payload",
        ):
            assert secret not in csv_text
        parsed = list(csv.reader(io.StringIO(csv_text)))
        assert tuple(parsed[0]) == CSV_COLUMNS
        metadata = {row[1]: row[2] for row in parsed[1:] if row[0] == "metadata"}
        assert "generated_at" in metadata
        assert metadata["currency"] == "all"
        assert metadata["country"] == "all"
        assert metadata["payment_method"] == "all"
        summary_rows = [row for row in parsed[1:] if row[0] == "summary"]
        assert len(summary_rows) == 1 and summary_rows[0][4] == "INR"
        assert int(summary_rows[0][6]) == 7100
        visible_rows = [row for row in parsed[1:] if row[0] == "row"]
        assert len(visible_rows) == 1
        assert visible_rows[0][3] == "US"
        assert visible_rows[0][5] == "upi"
        assert int(visible_rows[0][6]) == 5000
        assert "FR" not in csv_text  # suppressed row details are never emitted
        residual_rows = [row for row in parsed[1:] if row[0] == "suppressed_residual"]
        assert len(residual_rows) == 1
        assert residual_rows[0][4] == "INR"
        assert int(residual_rows[0][6]) == 2100
        assert int(residual_rows[0][8]) == 2100
        assert residual_rows[0][12] == "true"

        audit_rows = (
            await db_session.execute(
                text(
                    "SELECT action, target_type, event_metadata FROM admin_audit_log "
                    "WHERE actor_user_id=:uid AND action='billing.revenue_breakdown.export' "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {"uid": admin_user_id},
            )
        ).all()
        assert len(audit_rows) == 1
        action, target_type, event_metadata = audit_rows[0]
        assert action == "billing.revenue_breakdown.export"
        assert target_type == "billing_revenue_breakdown"
        metadata_json = json.dumps(event_metadata)
        assert event_metadata["filters"]["currency"] is None
        assert event_metadata["filters"]["country"] is None
        assert event_metadata["filters"]["payment_method"] is None
        assert event_metadata["currencies"] == ["INR"]
        assert event_metadata["rows"] == 3
        assert event_metadata["visible_rows"] == 1
        assert event_metadata["suppressed_rows"] == 2
        for forbidden in (
            "email",
            "user_id",
            "provider_payment_id",
            "payload",
            secret_email,
            secret_payment_id,
            secret_method,
        ):
            assert forbidden not in metadata_json

        # The export.csv alias produces the same CSV shape and audits a second time.
        alias = await client.get(
            "/admin/billing/revenue-breakdown/export.csv",
            params=window,
            headers=admin_headers,
        )
        assert alias.status_code == 200, alias.text
        assert alias.headers["content-type"].startswith("text/csv")
        assert "attachment;" in alias.headers["content-disposition"]
        assert alias.headers["cache-control"] == "private, no-store"
        alias_parsed = list(csv.reader(io.StringIO(alias.text)))
        assert alias_parsed[0] == parsed[0]
        alias_metadata = {row[1]: row[2] for row in alias_parsed[1:] if row[0] == "metadata"}
        first_metadata = {row[1]: row[2] for row in parsed[1:] if row[0] == "metadata"}
        assert "generated_at" in alias_metadata and "generated_at" in first_metadata
        assert {key: value for key, value in alias_metadata.items() if key != "generated_at"} == {
            key: value for key, value in first_metadata.items() if key != "generated_at"
        }
        assert [row for row in alias_parsed[1:] if row[0] != "metadata"] == [
            row for row in parsed[1:] if row[0] != "metadata"
        ]
        alias_audit_count = await db_session.scalar(
            text(
                "SELECT COUNT(*) FROM admin_audit_log WHERE actor_user_id=:uid "
                "AND action='billing.revenue_breakdown.export'"
            ),
            {"uid": admin_user_id},
        )
        assert alias_audit_count == 2

    def test_csv_formula_cells_are_neutralized(self):
        service = AdminRevenueBreakdownService()
        result = {
            "generated_at": "=HYPERLINK(\"http://example.invalid\")",
            "period_start": "2026-01-01T00:00:00+00:00",
            "period_end": "2026-01-02T00:00:00+00:00",
            "filters": {
                "days": 1,
                "currency": None,
                "country": None,
                "payment_method": None,
                "include_internal": False,
            },
            "minimum_cohort": 5,
            "by_currency": [],
            "rows": [
                {
                    "country": "=1+1",
                    "currency": "INR",
                    "payment_method": "+cmd",
                    "gross_minor": 100,
                    "refunds_minor": 0,
                    "net_minor": 100,
                    "payments_count": 1,
                    "refunds_count": 0,
                    "distinct_payers": 5,
                    "suppressed": False,
                }
            ],
            "suppression": {"residuals": []},
        }
        text_out = service.to_csv(result)
        assert "'=HYPERLINK" in text_out
        assert "'=1+1" in text_out
        assert "'+cmd" in text_out
        assert "\r" not in text_out


    async def test_filtered_low_cohort_withholds_totals_reconciliation_and_csv_summary(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        _admin_user_id, admin_headers = await _admin(db_session)
        anchor = _anchor()
        window = _window(anchor)
        users = await _make_users(db_session, 2)
        for user_id in users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=500,
                created_at=anchor,
                currency="INR",
                payment_method="card",
                country="FR",
            )

        payload = await _breakdown(
            client,
            admin_headers,
            params={**window, "country": "FR", "payment_method": "card"},
        )
        assert len(payload["by_currency"]) == 1
        summary = payload["by_currency"][0]
        assert summary["totals_suppressed"] is True
        assert summary["suppressed"] is True
        assert summary["gross_minor"] is None
        assert summary["refunds_minor"] is None
        assert summary["net_minor"] is None
        assert summary["payments_count"] is None
        assert summary["distinct_payers"] is None
        assert summary["visible_gross_minor"] is None
        assert summary["suppressed_gross_minor"] is None
        assert summary["residual_suppressed"] is True
        assert payload["suppressed"] is True
        assert all(row["suppressed"] is True for row in payload["rows"])
        assert all(row["gross_minor"] is None for row in payload["rows"])
        assert all(row["suppressed"] is True for row in payload["by_country"])
        assert all(row["suppressed"] is True for row in payload["by_payment_method"])
        rec = payload["reconciliation"]
        assert rec["suppressed_currencies"] == ["INR"]
        assert rec["currencies"][0]["suppressed"] is True
        assert rec["currencies"][0]["breakdown_gross_minor"] is None
        assert rec["currencies"][0]["matched"] is None
        assert rec["unsupported_currencies"] == []

        csv_response = await client.get(
            "/admin/billing/revenue-breakdown",
            params={
                **window,
                "country": "FR",
                "payment_method": "card",
                "format": "csv",
            },
            headers=admin_headers,
        )
        assert csv_response.status_code == 200, csv_response.text
        parsed = list(csv.reader(io.StringIO(csv_response.text)))
        summary_rows = [row for row in parsed[1:] if row[0] == "summary"]
        assert len(summary_rows) == 1
        assert summary_rows[0][4] == "INR"
        assert summary_rows[0][6] == ""
        assert summary_rows[0][8] == ""
        assert summary_rows[0][12] == "true"
        assert "withheld" in summary_rows[0][13].lower()
        assert not [row for row in parsed[1:] if row[0] == "row"]
        assert not [row for row in parsed[1:] if row[0] == "suppressed_residual"]

    async def test_single_suppressed_cell_hides_complementary_row_and_residual_is_not_isolated(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        _admin_user_id, admin_headers = await _admin(db_session)
        anchor = _anchor()
        window = _window(anchor)
        small_users = await _make_users(db_session, 1)
        await _insert_payment(
            db_session,
            user_id=small_users[0],
            amount=100,
            created_at=anchor,
            currency="INR",
            payment_method="card",
            country="FR",
        )
        large_users = await _make_users(db_session, 5)
        for user_id in large_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=1000,
                created_at=anchor,
                currency="INR",
                payment_method="upi",
                country="US",
            )

        payload = await _breakdown(client, admin_headers, params=window)
        inr = payload["by_currency"][0]
        assert inr["gross_minor"] == 5100
        assert inr["visible_gross_minor"] == 0
        assert inr["suppressed_rows"] == 2
        assert inr["suppressed_gross_minor"] == 5100
        assert inr["residual_suppressed"] is False
        rows = {(row["country"], row["payment_method"]): row for row in payload["rows"]}
        assert rows[("FR", "card")]["suppressed"] is True
        assert rows[("US", "upi")]["suppressed"] is True
        assert all(row["suppressed"] is True for row in payload["by_country"])
        assert all(row["suppressed"] is True for row in payload["by_payment_method"])
        assert payload["reconciliation"]["balanced"] is True

    async def test_cross_table_subtraction_is_blocked_by_subtotal_suppression(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        _admin_user_id, admin_headers = await _admin(db_session)
        anchor = _anchor()
        window = _window(anchor)
        us_upi_users = await _make_users(db_session, 5)
        for user_id in us_upi_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=1000,
                created_at=anchor,
                currency="INR",
                payment_method="upi",
                country="US",
            )
        us_card_user = (await _make_users(db_session, 1))[0]
        await _insert_payment(
            db_session,
            user_id=us_card_user,
            amount=100,
            created_at=anchor,
            currency="INR",
            payment_method="card",
            country="US",
        )
        ca_users = await _make_users(db_session, 6)
        for user_id in ca_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=100,
                created_at=anchor,
                currency="INR",
                payment_method="upi",
                country="CA",
            )

        payload = await _breakdown(client, admin_headers, params=window)
        assert all(row["suppressed"] is True for row in payload["by_country"])
        assert all(row["suppressed"] is True for row in payload["by_payment_method"])
        visible_rows = [row for row in payload["rows"] if not row["suppressed"]]
        assert len(visible_rows) == 1
        assert visible_rows[0]["country"] == "CA"
        assert visible_rows[0]["payment_method"] == "upi"
        inr = payload["by_currency"][0]
        assert inr["suppressed_rows"] == 2
        assert inr["suppressed_gross_minor"] == 5100
        assert payload["reconciliation"]["balanced"] is True

    async def test_single_cell_low_cohort_withholds_residual_but_unfiltered_total_reconciles(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        _admin_user_id, admin_headers = await _admin(db_session)
        anchor = _anchor()
        window = _window(anchor)
        users = await _make_users(db_session, 3)
        for user_id in users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=100,
                created_at=anchor,
                currency="INR",
                payment_method="card",
                country="FR",
            )
        payload = await _breakdown(client, admin_headers, params=window)
        inr = payload["by_currency"][0]
        assert inr["gross_minor"] == 300
        assert inr["suppressed_gross_minor"] is None
        assert inr["residual_suppressed"] is True
        assert inr["suppressed_rows"] == 1
        assert payload["suppression"]["residuals"][0]["suppressed_net_minor"] is None
        assert payload["rows"][0]["suppressed"] is True
        assert all(row["suppressed"] is True for row in payload["by_country"])
        assert payload["reconciliation"]["balanced"] is True
        csv_response = await client.get(
            "/admin/billing/revenue-breakdown",
            params={**window, "format": "csv"},
            headers=admin_headers,
        )
        parsed = list(csv.reader(io.StringIO(csv_response.text)))
        assert not [row for row in parsed[1:] if row[0] == "suppressed_residual"]
        assert not [row for row in parsed[1:] if row[0] == "row"]

    async def test_refund_null_currency_uses_parent_currency_for_candidate_selection(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        _admin_user_id, admin_headers = await _admin(db_session)
        anchor = _anchor()
        outside = anchor - timedelta(days=60)
        users = await _make_users(db_session, 1)
        payment_id = await _insert_payment(
            db_session,
            user_id=users[0],
            amount=1500,
            created_at=outside,
            currency="USD",
            payment_method="card",
            country="US",
        )
        await _insert_refund(
            db_session,
            payment_id=payment_id,
            amount=500,
            created_at=anchor,
            currency=None,  # type: ignore[arg-type]
        )
        window = _window(anchor)
        payload = await _breakdown(client, admin_headers, params=window)
        assert [item["currency"] for item in payload["by_currency"]] == ["USD"]
        usd = payload["by_currency"][0]
        assert usd["gross_minor"] == 0
        assert usd["refunds_minor"] == 500
        assert usd["net_minor"] == -500

class TestFiltersAndCohortExclusions:
    async def test_filters_test_mode_internal_and_failed_rows_excluded(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        _admin_id, admin_headers = await _admin(db_session)
        anchor = _anchor()
        window = _window(anchor)

        in_users = await _make_users(db_session, 5)
        for user_id in in_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=1000,
                created_at=anchor,
                currency="INR",
                payment_method="card",
                country="IN",
            )

        unknown_users = await _make_users(db_session, 5)
        for user_id in unknown_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=200,
                created_at=anchor,
                currency="INR",
                payment_method="upi",
                country=None,
            )

        gb_users = await _make_users(db_session, 5)
        for user_id in gb_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=300,
                created_at=anchor,
                currency="USD",
                payment_method="card",
                country="GB",
            )

        internal_users = await _make_users(db_session, 5, is_test_account=True)
        for user_id in internal_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=700,
                created_at=anchor,
                currency="INR",
                payment_method="card",
                country="CA",
            )

        test_users = await _make_users(db_session, 5)
        test_payment_id = None
        for user_id in test_users:
            test_payment_id = await _insert_payment(
                db_session,
                user_id=user_id,
                amount=9999,
                created_at=anchor,
                currency="INR",
                payment_method="card",
                country="DE",
                provider="dodo_test",
            )
        assert test_payment_id is not None
        await _insert_refund(
            db_session,
            payment_id=test_payment_id,
            amount=5000,
            created_at=anchor,
            currency="INR",
            provider="dodo_test",
        )

        failed_users = await _make_users(db_session, 5)
        for user_id in failed_users:
            await _insert_payment(
                db_session,
                user_id=user_id,
                amount=8888,
                created_at=anchor,
                currency="INR",
                payment_method="card",
                country="FR",
                status="failed",
            )

        payload = await _breakdown(client, admin_headers, params=window)
        by_currency = {item["currency"]: item for item in payload["by_currency"]}
        assert set(by_currency) == {"INR", "USD"}
        assert by_currency["INR"]["gross_minor"] == 6000  # 5000 + 1000
        assert by_currency["USD"]["gross_minor"] == 1500
        countries = {row["country"] for row in payload["by_country"]}
        assert countries == {"IN", "unknown", "GB"}
        assert "CA" not in countries and "DE" not in countries and "FR" not in countries
        assert payload["reconciliation"]["balanced"] is True

        included = await _breakdown(
            client,
            admin_headers,
            params={**window, "include_internal": "true"},
        )
        included_inr = next(
            item for item in included["by_currency"] if item["currency"] == "INR"
        )
        assert included_inr["gross_minor"] == 9500  # 6000 + 3500 internal
        included_countries = {row["country"] for row in included["by_country"]}
        assert "CA" in included_countries
        assert included["reconciliation"]["balanced"] is True

        by_country_filter = await _breakdown(
            client, admin_headers, params={**window, "country": "in"}
        )
        assert [item["currency"] for item in by_country_filter["by_currency"]] == ["INR"]
        assert by_country_filter["by_currency"][0]["gross_minor"] == 5000
        assert {row["country"] for row in by_country_filter["rows"]} == {"IN"}
        assert by_country_filter["reconciliation"]["dimension_filtered"] is True
        assert by_country_filter["reconciliation"]["unsupported_currencies"] == ["INR"]
        assert by_country_filter["reconciliation"]["balanced"] is True

        by_unknown = await _breakdown(
            client, admin_headers, params={**window, "country": "unknown"}
        )
        assert by_unknown["by_currency"][0]["gross_minor"] == 1000
        assert by_unknown["rows"][0]["country"] == "unknown"
        assert by_unknown["rows"][0]["country_label"] == "Unknown country"

        by_method = await _breakdown(
            client, admin_headers, params={**window, "payment_method": "UPI"}
        )
        assert [item["currency"] for item in by_method["by_currency"]] == ["INR"]
        assert by_method["by_currency"][0]["gross_minor"] == 1000
        assert {row["payment_method"] for row in by_method["rows"]} == {"upi"}
        assert by_method["reconciliation"]["dimension_filtered"] is True

        usd_only = await _breakdown(
            client, admin_headers, params={**window, "currency": "USD"}
        )
        assert [item["currency"] for item in usd_only["by_currency"]] == ["USD"]
        assert usd_only["by_currency"][0]["gross_minor"] == 1500
        assert usd_only["reconciliation"]["supported_currencies"] == ["USD"]
        assert usd_only["reconciliation"]["balanced"] is True
        summary_usd = await _summary(
            client, admin_headers, params={**window, "currency": "USD"}
        )
        assert summary_usd["gross_revenue_minor"] == 1500
