"""Campaign cost ledger and first-touch ROI reporting regressions (#2070)."""

from __future__ import annotations

import importlib.util
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import models
from app.services import campaign_cost_service as service

PREFIX = "test_campaign_"
CAMPAIGN_PREFIX = "cctest"
# Fixed historical window keeps report assertions independent of leftover rows
# from other suites in the shared test database.
INSIDE = datetime(2021, 1, 10, 12, 0, tzinfo=timezone.utc)
REPORT_QUERY = "start_date=2021-01-01&end_date=2021-01-30"


@pytest.fixture
async def _clean_campaign_rows(db_session: AsyncSession):
    async def clean() -> None:
        await db_session.execute(
            text(
                "DELETE FROM payment_refunds WHERE payment_id IN ("
                "SELECT id FROM payments WHERE provider_payment_id LIKE 'cc_test_%')"
            )
        )
        await db_session.execute(
            text(
                "DELETE FROM usage_analytics WHERE user_id IN ("
                "SELECT id FROM users WHERE email LIKE :prefix)"
            ),
            {"prefix": f"{PREFIX}%"},
        )
        await db_session.execute(
            text(
                "DELETE FROM trial_attributions WHERE user_id IN ("
                "SELECT id FROM users WHERE email LIKE :prefix)"
            ),
            {"prefix": f"{PREFIX}%"},
        )
        await db_session.execute(
            text("DELETE FROM device_trials WHERE device_fingerprint LIKE 'cc_test_trial_%'")
        )
        await db_session.execute(
            text("DELETE FROM users WHERE email LIKE :prefix"),
            {"prefix": f"{PREFIX}%"},
        )
        await db_session.execute(
            text("DELETE FROM campaign_costs WHERE campaign LIKE :prefix"),
            {"prefix": f"{CAMPAIGN_PREFIX}%"},
        )
        await db_session.commit()

    await clean()
    yield
    await clean()


def _campaign(label: str) -> str:
    return f"{CAMPAIGN_PREFIX}{label}{uuid.uuid4().hex[:8]}"


def _json(response) -> dict:
    return json.loads(response.text)


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
    created_at: datetime | None = None,
    is_test_account: bool = False,
) -> str:
    user_id = str(uuid.uuid4())
    db.add(
        models.User(
            id=user_id,
            email=f"{PREFIX}{user_id.replace('-', '')}@example.com",
            name="Campaign Test User",
            role=role,
            email_verified=True,
            subscription_plan="free",
            subscription_status="inactive",
            trial_used=False,
            is_test_account=is_test_account,
            created_at=created_at or datetime.now(timezone.utc),
        )
    )
    await db.commit()
    return user_id


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_campaign_{uuid.uuid4().hex}"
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


async def _admin_headers(db: AsyncSession) -> dict[str, str]:
    return await _session_headers(db, await _create_user(db, role="admin"))


async def _seed_signup_attribution(
    db: AsyncSession,
    *,
    user_id: str,
    campaign: str | None,
    source: str | None = "google",
    created_at: datetime | None = None,
) -> None:
    metadata: dict[str, object] = {"landing_path": "/pricing"}
    if source:
        metadata["utm_source"] = source
    if campaign:
        metadata["utm_campaign"] = campaign
    db.add(
        models.UsageAnalytics(
            user_id=user_id,
            action="traffic_signup",
            resource_type="traffic_source",
            event_metadata=metadata,
            ip_address=None,
            user_agent=None,
            is_test_event=False,
            created_at=created_at or datetime.now(timezone.utc),
        )
    )
    await db.commit()


async def _seed_payment(
    db: AsyncSession,
    *,
    user_id: str,
    amount: int = 10000,
    currency: str = "INR",
    status: str = "paid",
    created_at: datetime | None = None,
) -> models.Payment:
    payment = models.Payment(
        user_id=user_id,
        provider="dodo",
        provider_payment_id=f"cc_test_pay_{uuid.uuid4().hex}",
        amount=amount,
        currency=currency,
        status=status,
        created_at=created_at or datetime.now(timezone.utc),
    )
    db.add(payment)
    await db.commit()
    await db.refresh(payment)
    return payment


async def _seed_refund(
    db: AsyncSession,
    *,
    payment: models.Payment,
    amount: int,
    created_at: datetime | None = None,
    status: str = "succeeded",
) -> None:
    db.add(
        models.PaymentRefund(
            payment_id=payment.id,
            provider="dodo",
            provider_refund_id=f"cc_test_refund_{uuid.uuid4().hex}",
            amount=amount,
            currency=payment.currency,
            status=status,
            created_at=created_at or datetime.now(timezone.utc),
        )
    )
    await db.commit()


async def _seed_trial_attribution(
    db: AsyncSession,
    *,
    user_id: str | None,
    campaign: str | None,
    source: str | None = "google",
    consent_granted: bool = True,
    trial_started_at: datetime | None = None,
) -> None:
    fingerprint = f"cc_test_trial_{uuid.uuid4().hex}"
    trial = models.DeviceTrial(
        device_fingerprint=fingerprint,
        usage_count=1,
        blocked=False,
        created_at=trial_started_at or datetime.now(timezone.utc),
        last_used=trial_started_at or datetime.now(timezone.utc),
    )
    db.add(trial)
    await db.flush()
    db.add(
        models.TrialAttribution(
            trial_id=trial.id,
            user_id=user_id,
            consent_granted=consent_granted,
            acquisition_source=source if consent_granted else None,
            acquisition_campaign=campaign if consent_granted else None,
            trial_started_at=trial_started_at or datetime.now(timezone.utc),
        )
    )
    await db.commit()


def _load_migration(filename: str):
    path = Path(__file__).parents[1] / "alembic" / "versions" / filename
    spec = importlib.util.spec_from_file_location("latexy_campaign_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestMigrationAndModel:
    def test_migration_is_additive_reversible_and_chains_to_0123(self):
        migration = _load_migration("0124_campaign_cost_reporting.py")
        assert migration.revision == "0124_campaign_cost_reporting"
        assert migration.down_revision == "0123_tenant_benchmark_opt_in"

        created: list[str] = []
        indexes: list[str] = []
        unique_indexes: list[str] = []
        dropped: list[tuple[str, str]] = []

        class FakeOp:
            def create_table(self, name, *args, **kwargs):
                created.append(name)
                self.columns = {
                    getattr(column, "name", str(column)) for column in args
                }
                self.constraints = {
                    getattr(constraint, "name", None) for constraint in args
                }

            def create_index(self, name, table, columns, **kwargs):
                indexes.append(name)
                if kwargs.get("unique"):
                    unique_indexes.append(name)

            def drop_index(self, name, table_name):
                dropped.append(("index", name))

            def drop_table(self, name):
                dropped.append(("table", name))

        migration.op = FakeOp()
        migration.upgrade()
        assert created == ["campaign_costs"]
        assert indexes == [
            "idx_campaign_costs_period",
            "idx_campaign_costs_campaign",
            "idx_campaign_costs_currency_period",
            "uq_campaign_costs_natural_key",
        ]
        assert unique_indexes == ["uq_campaign_costs_natural_key"]
        migration.downgrade()
        assert dropped == [
            ("index", "uq_campaign_costs_natural_key"),
            ("index", "idx_campaign_costs_currency_period"),
            ("index", "idx_campaign_costs_campaign"),
            ("index", "idx_campaign_costs_period"),
            ("table", "campaign_costs"),
        ]

    def test_model_declares_cost_columns_and_constraints(self):
        table = models.CampaignCost.__table__
        assert {
            "id",
            "campaign",
            "source",
            "period_start",
            "period_end",
            "spend_minor",
            "currency",
            "notes",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        } <= set(table.c.keys())
        constraints = {constraint.name for constraint in table.constraints}
        assert {
            "ck_campaign_costs_spend_positive",
            "ck_campaign_costs_currency",
            "ck_campaign_costs_period",
            "ck_campaign_costs_notes",
        } <= constraints
        assert "uq_campaign_costs_natural_key" in {
            index.name for index in table.indexes
        }


class TestValidationAndSuppression:
    def test_labels_are_allowlisted_and_never_free_form(self):
        assert service.normalize_label("  Launch_2026 ", field="campaign") == "launch_2026"
        for invalid in (
            "free form",
            "person@example.com",
            "https://evil.example",
            "a" * 65,
            "",
            None,
        ):
            with pytest.raises(ValueError):
                service.normalize_label(invalid, field="campaign")

    def test_period_currency_spend_and_notes_are_bounded(self):
        assert service.normalize_period("2026-01-01", "2026-01-31") == (
            date(2026, 1, 1),
            date(2026, 1, 31),
        )
        with pytest.raises(ValueError):
            service.normalize_period("2026-02-01", "2026-01-31")
        with pytest.raises(ValueError):
            service.normalize_period("2025-01-01", "2026-06-01")
        assert service.normalize_currency(" inr ") == "INR"
        assert service.normalize_currency("jpy") == "JPY"
        assert service.normalize_currency("KWD") == "KWD"
        assert service.normalize_currency("bhd") == "BHD"
        assert service.currency_exponent("JPY") == 0
        assert service.currency_exponent("KRW") == 0
        assert service.currency_exponent("KWD") == 3
        assert service.currency_exponent("BHD") == 3
        assert service.currency_exponent("CLF") == 4
        assert service.currency_exponent("INR") == 2
        for invalid_currency in ("XXX", "RUPEES", "ZZZ", "ABC", 123):
            with pytest.raises(ValueError):
                service.normalize_currency(invalid_currency)
        assert service.is_supported_currency("USD")
        assert not service.is_supported_currency("ZZZ")
        for invalid in (0, -5, True, 10**16):
            with pytest.raises(ValueError):
                service.normalize_spend_minor(invalid)
        assert service.normalize_notes("  line one\nline two  ") == "line one line two"
        with pytest.raises(ValueError):
            service.normalize_notes("x" * 501)

    def test_suppression_rules_hide_small_cohorts_and_ratios(self):
        visible = service._campaign_row(
            campaign="launch",
            cost_sources=["google"],
            acquisition_sources=["google"],
            cost_entry_count=1,
            spend_minor=50000,
            currency="INR",
            attributed_signups=5,
            paid_conversions=5,
            revenue_minor=60000,
            period_months=1.0,
        )
        assert visible["attributed_signups"] == 5
        assert visible["paid_conversions"] == 5
        assert visible["revenue_minor"] == 60000
        assert visible["cac_minor"] == 10000
        assert visible["roas"] == 1.2
        assert visible["payback_months"] == 0.83
        assert visible["suppressed_cells"] == []

        zero = service._campaign_row(
            campaign="organic",
            cost_sources=[],
            acquisition_sources=[],
            cost_entry_count=0,
            spend_minor=0,
            currency="INR",
            attributed_signups=0,
            paid_conversions=0,
            revenue_minor=0,
            period_months=1.0,
        )
        assert zero["attributed_signups"] == 0
        assert zero["paid_conversions"] == 0
        assert zero["revenue_minor"] == 0
        assert zero["roas"] is None
        assert zero["cac_minor"] is None
        assert zero["suppressed"] is False

        small = service._campaign_row(
            campaign="small",
            cost_sources=["meta"],
            acquisition_sources=["meta"],
            cost_entry_count=1,
            spend_minor=15000,
            currency="INR",
            attributed_signups=4,
            paid_conversions=2,
            revenue_minor=20000,
            period_months=1.0,
        )
        assert small["spend_minor"] == 15000
        assert small["attributed_signups"] is None
        assert small["paid_conversions"] is None
        assert small["revenue_minor"] is None
        assert small["cac_minor"] is None
        assert small["roas"] is None
        assert small["payback_months"] is None
        assert small["suppressed"] is True
        assert "attributed_signups" in small["suppressed_cells"]

        few_paid = service._campaign_row(
            campaign="few-paid",
            cost_sources=[],
            acquisition_sources=[],
            cost_entry_count=0,
            spend_minor=0,
            currency="INR",
            attributed_signups=5,
            paid_conversions=3,
            revenue_minor=30000,
            period_months=1.0,
        )
        assert few_paid["attributed_signups"] == 5
        assert few_paid["paid_conversions"] is None
        assert few_paid["revenue_minor"] is None
        assert few_paid["suppressed"] is True
        assert "paid_conversions" in few_paid["suppressed_cells"]

        unattributed = service._unattributed_row(
            currency="INR", signups=2, paid_conversions=1, revenue_minor=10000
        )
        assert unattributed["is_unattributed"] is True
        assert unattributed["attributed_signups"] is None
        assert unattributed["suppressed"] is True


class TestAttributionSuppressionAndDates:
    def test_signup_without_campaign_settles_user_and_does_not_fall_through_to_trial(self):
        mapping, basis = service._attribution_campaigns(
            signup_ids=["u1", "u2", "u3", "u4"],
            traffic_rows=[
                # Earliest signup row has source only and no utm_campaign: this
                # settles u1 as unattributed even though a trial has a campaign.
                ("u1", {"landing_path": "/pricing", "utm_source": "google"}),
                # u2 has a later traffic row with campaign which must not replace
                # the first-touch unattributed row.
                ("u2", {"landing_path": "/"}),
                ("u2", {"landing_path": "/", "utm_campaign": "late-touch"}),
                # u3 has a real first-touch campaign.
                ("u3", {"landing_path": "/", "utm_campaign": "launch", "utm_source": "meta"}),
            ],
            trial_rows=[
                ("u1", "later-trial-campaign", "google"),
                ("u2", "later-trial-campaign", "google"),
                # u4 has only a trial row, so it is attributed by trial fallback.
                ("u4", "trial-fallback", "google"),
            ],
        )
        assert mapping == {
            "u3": ("launch", "meta"),
            "u4": ("trial-fallback", "google"),
        }
        assert basis == {"traffic_signup": 1, "trial_attribution": 1}

    def test_earliest_consented_trial_settles_user_even_without_campaign(self):
        mapping, _basis = service._attribution_campaigns(
            signup_ids=["u1", "u2"],
            traffic_rows=[],
            trial_rows=[
                # First consented trial has no campaign: u1 must stay
                # unattributed and not be reassigned to the later trial row.
                ("u1", None, "google"),
                ("u1", "later-campaign", "meta"),
                # First trial has a campaign; second is ignored.
                ("u2", "first-campaign", "google"),
                ("u2", "second-campaign", "meta"),
            ],
        )
        assert mapping == {"u2": ("first-campaign", "google")}

    def test_cac_is_none_when_no_spend_is_recorded(self):
        ratios = service._ratios(
            spend_minor=0,
            paid_conversions=5,
            revenue_minor=0,
            period_months=1.0,
        )
        assert ratios["cac_minor"] is None
        assert ratios["roas"] is None
        assert ratios["payback_months"] is None

        organic = service._campaign_row(
            campaign="organic",
            cost_sources=[],
            acquisition_sources=["seo"],
            cost_entry_count=0,
            spend_minor=0,
            currency="INR",
            attributed_signups=5,
            paid_conversions=5,
            revenue_minor=50000,
            period_months=1.0,
        )
        assert organic["spend_minor"] == 0
        assert organic["cac_minor"] is None
        assert organic["roas"] is None
        assert organic["payback_months"] is None
        assert organic["suppressed"] is False

    def test_small_non_payer_complement_is_suppressed(self):
        # 6 signups - 5 paid = 1 inferred non-payer: must not be derivable.
        row = service._campaign_row(
            campaign="almost-all-paid",
            cost_sources=["meta"],
            acquisition_sources=["meta"],
            cost_entry_count=1,
            spend_minor=50000,
            currency="INR",
            attributed_signups=6,
            paid_conversions=5,
            revenue_minor=50000,
            period_months=1.0,
        )
        assert row["suppressed"] is True
        assert row["attributed_signups"] is None
        assert row["paid_conversions"] is None
        assert row["revenue_minor"] is None
        assert row["cac_minor"] is None
        assert "attributed_signups" in row["suppressed_cells"]

        # 5 signups - 0 paid = 5 non-payers is outside the 1-4 range and safe.
        zero_paid = service._campaign_row(
            campaign="no-paid",
            cost_sources=["meta"],
            acquisition_sources=["meta"],
            cost_entry_count=1,
            spend_minor=50000,
            currency="INR",
            attributed_signups=5,
            paid_conversions=0,
            revenue_minor=0,
            period_months=1.0,
        )
        assert zero_paid["suppressed"] is False
        assert zero_paid["attributed_signups"] == 5
        assert zero_paid["paid_conversions"] == 0
        assert zero_paid["cac_minor"] is None

        unattributed = service._unattributed_row(
            currency="INR", signups=6, paid_conversions=5, revenue_minor=50000
        )
        assert unattributed["suppressed"] is True
        assert unattributed["attributed_signups"] is None
        assert unattributed["paid_conversions"] is None

    def test_cost_period_outside_range_flag_is_reported(self):
        row = service._campaign_row(
            campaign="overshoot",
            cost_sources=["google"],
            acquisition_sources=["google"],
            cost_entry_count=1,
            spend_minor=50000,
            currency="INR",
            attributed_signups=5,
            paid_conversions=5,
            revenue_minor=50000,
            period_months=1.0,
            cost_entries_extending_outside_range=1,
            spend_minor_entries_extending_outside_range=50000,
        )
        assert row["cost_entries_extending_outside_range"] == 1
        assert row["spend_minor_entries_extending_outside_range"] == 50000
        assert row["cost_period_extends_outside_range"] is True

    def test_resolve_period_default_end_is_today_and_date_overflow_is_safe(self):
        from app.services.traffic_source_service import resolve_period

        now = datetime(2026, 3, 15, 10, 30, tzinfo=timezone.utc)
        start_at, end_at = resolve_period(
            days=30, start_date=date(2026, 3, 1), end_date=None, now=now
        )
        assert start_at == datetime(2026, 3, 1, tzinfo=timezone.utc)
        assert end_at == datetime(2026, 3, 16, tzinfo=timezone.utc)
        assert (end_at - timedelta(days=1)).date() == date(2026, 3, 15)

        with pytest.raises(ValueError, match="out of range"):
            resolve_period(
                days=30,
                start_date=date(9999, 12, 31),
                end_date=date(9999, 12, 31),
            )
        with pytest.raises(ValueError, match="out of range"):
            resolve_period(
                days=30,
                start_date=None,
                end_date=date(9999, 12, 31),
            )

    def test_duplicate_natural_key_normalization_handles_null_source(self):
        cleaned = service.normalize_entry_payload(
            {
                "campaign": " Launch ",
                "period_start": "2026-01-01",
                "period_end": "2026-01-07",
                "spend_minor": 1000,
                "currency": "inr",
            }
        )
        key = service._key_from_cleaned(cleaned)
        assert key == ("launch", "", date(2026, 1, 1), date(2026, 1, 7), "INR")
        assert service._key_from_cleaned(cleaned) == service._key_from_cleaned(
            {**cleaned, "source": None, "spend_minor": 9999, "notes": "different"}
        )

    def test_unexpected_route_error_is_logged(self, monkeypatch):
        from app.api import campaign_cost_routes

        logged: list[tuple] = []
        monkeypatch.setattr(
            campaign_cost_routes.logger,
            "exception",
            lambda *args, **kwargs: logged.append((args, kwargs)),
        )
        error = campaign_cost_routes._error(RuntimeError("boom"))
        assert error.status_code == 503
        assert logged

    def test_conflict_maps_to_409(self):
        from app.api import campaign_cost_routes

        error = campaign_cost_routes._error(
            service.CampaignCostConflict("duplicate natural key")
        )
        assert error.status_code == 409

    def test_strict_int_rejects_boolean_spend_in_route_models(self):
        from pydantic import ValidationError

        from app.api.campaign_cost_routes import (
            CampaignCostPayload,
            CampaignCostUpdateRequest,
        )

        base = {
            "campaign": "launch",
            "period_start": "2026-12-01",
            "period_end": "2026-12-07",
        }
        with pytest.raises(ValidationError):
            CampaignCostPayload(**base, spend_minor=True)
        with pytest.raises(ValidationError):
            CampaignCostPayload(**base, spend_minor="1000")
        with pytest.raises(ValidationError):
            CampaignCostUpdateRequest(
                spend_minor=True, reason="Invalid boolean spend value"
            )
        assert CampaignCostPayload(**base, spend_minor=1000).spend_minor == 1000


@pytest.mark.usefixtures("_clean_campaign_rows")
class TestCostCrudAndAudit:
    async def test_create_correct_delete_records_full_audit_trail(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        campaign = _campaign("crud")
        payload = {
            "campaign": campaign.upper(),
            "source": "Google",
            "period_start": "2026-12-01",
            "period_end": "2026-12-07",
            "spend_minor": 50000,
            "currency": "inr",
            "notes": "  Invoice  42  ",
        }
        created = await client.post(
            "/admin/analytics/campaign-costs", headers=headers, json=payload
        )
        assert created.status_code == 201, created.text
        body = created.json()
        cost_id = body["id"]
        assert body["campaign"] == campaign
        assert body["source"] == "google"
        assert body["currency"] == "INR"
        assert body["spend_minor"] == 50000
        assert body["notes"] == "Invoice 42"

        audit_created = (
            await db_session.execute(
                select(models.AdminAuditLog).where(
                    models.AdminAuditLog.action == service.AUDIT_ACTION_CREATED,
                    models.AdminAuditLog.target_id == cost_id,
                )
            )
        ).scalar_one()
        assert audit_created.target_type == "campaign_cost"
        assert audit_created.before_state is None
        assert audit_created.after_state["spend_minor"] == 50000

        corrected = await client.patch(
            f"/admin/analytics/campaign-costs/{cost_id}",
            headers=headers,
            json={
                "spend_minor": 70000,
                "notes": None,
                "reason": "Corrected invoice total",
            },
        )
        assert corrected.status_code == 200, corrected.text
        assert corrected.json()["spend_minor"] == 70000
        assert corrected.json()["notes"] is None

        audit_updated = (
            await db_session.execute(
                select(models.AdminAuditLog).where(
                    models.AdminAuditLog.action == service.AUDIT_ACTION_UPDATED,
                    models.AdminAuditLog.target_id == cost_id,
                )
            )
        ).scalar_one()
        assert audit_updated.before_state["spend_minor"] == 50000
        assert audit_updated.after_state["spend_minor"] == 70000
        assert audit_updated.reason == "Corrected invoice total"

        # A correction without a reason is rejected and leaves the row intact.
        no_reason = await client.patch(
            f"/admin/analytics/campaign-costs/{cost_id}",
            headers=headers,
            json={"spend_minor": 90000},
        )
        assert no_reason.status_code == 422

        listed = await client.get(
            f"/admin/analytics/campaign-costs?campaign={campaign}", headers=headers
        )
        assert listed.status_code == 200, listed.text
        assert listed.json()["total"] == 1
        assert listed.json()["items"][0]["spend_minor"] == 70000

        missing_reason = await client.delete(
            f"/admin/analytics/campaign-costs/{cost_id}", headers=headers
        )
        assert missing_reason.status_code == 422

        deleted = await client.delete(
            f"/admin/analytics/campaign-costs/{cost_id}",
            headers=headers,
            params={"reason": "Duplicate entry"},
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted"] is True

        audit_deleted = (
            await db_session.execute(
                select(models.AdminAuditLog).where(
                    models.AdminAuditLog.action == service.AUDIT_ACTION_DELETED,
                    models.AdminAuditLog.target_id == cost_id,
                )
            )
        ).scalar_one()
        assert audit_deleted.before_state["spend_minor"] == 70000
        assert audit_deleted.reason == "Duplicate entry"

        again = await client.delete(
            f"/admin/analytics/campaign-costs/{cost_id}",
            headers=headers,
            params={"reason": "Repeat delete"},
        )
        assert again.status_code == 404

    async def test_validation_failures_create_nothing(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        before = (
            await db_session.execute(select(func.count(models.CampaignCost.id)))
        ).scalar_one()
        invalid_payloads = [
            {
                "campaign": "person@example.com",
                "period_start": "2026-12-01",
                "period_end": "2026-12-07",
                "spend_minor": 1000,
            },
            {
                "campaign": "launch",
                "period_start": "2026-12-08",
                "period_end": "2026-12-07",
                "spend_minor": 1000,
            },
            {
                "campaign": "launch",
                "period_start": "2026-12-01",
                "period_end": "2026-12-07",
                "spend_minor": 0,
            },
            {
                "campaign": "launch",
                "period_start": "2026-12-01",
                "period_end": "2026-12-07",
                "spend_minor": 1000,
                "currency": "rupee",
            },
            {
                "campaign": "launch",
                "period_start": "2026-12-01",
                "period_end": "2026-12-07",
                "spend_minor": 1000,
                "currency": "ZZZ",
            },
            {
                "campaign": "launch",
                "period_start": "2026-12-01",
                "period_end": "2026-12-07",
                "spend_minor": True,
            },
            {
                "campaign": "launch",
                "period_start": "2026-12-01",
                "period_end": "2026-12-07",
                "spend_minor": 1000,
                "email": "person@example.com",
            },
        ]
        for payload in invalid_payloads:
            response = await client.post(
                "/admin/analytics/campaign-costs", headers=headers, json=payload
            )
            assert response.status_code == 422, response.text
        after = (
            await db_session.execute(select(func.count(models.CampaignCost.id)))
        ).scalar_one()
        assert after == before

    async def test_duplicate_create_and_edit_collision_are_conflicts(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        campaign = _campaign("dup")
        payload = {
            "campaign": campaign,
            "source": "google",
            "period_start": "2026-12-01",
            "period_end": "2026-12-07",
            "spend_minor": 50000,
            "currency": "INR",
        }
        first = await client.post(
            "/admin/analytics/campaign-costs", headers=headers, json=payload
        )
        assert first.status_code == 201, first.text

        replay = await client.post(
            "/admin/analytics/campaign-costs", headers=headers, json=payload
        )
        assert replay.status_code == 409, replay.text
        assert "already exists" in replay.json()["detail"]

        # A missing source duplicates another missing-source row too (NULL is
        # coalesced into the natural key, unlike a plain SQL unique index).
        no_source = {**payload, "source": None, "campaign": _campaign("dup-nosrc")}
        assert (
            await client.post(
                "/admin/analytics/campaign-costs", headers=headers, json=no_source
            )
        ).status_code == 201
        assert (
            await client.post(
                "/admin/analytics/campaign-costs", headers=headers, json=no_source
            )
        ).status_code == 409

        other = await client.post(
            "/admin/analytics/campaign-costs",
            headers=headers,
            json={**payload, "source": "meta"},
        )
        assert other.status_code == 201, other.text
        collision = await client.patch(
            f"/admin/analytics/campaign-costs/{other.json()['id']}",
            headers=headers,
            json={"source": "google", "reason": "Try to collide with existing row"},
        )
        assert collision.status_code == 409, collision.text

        listed = await client.get(
            f"/admin/analytics/campaign-costs?campaign={campaign}", headers=headers
        )
        assert listed.json()["total"] == 2

    async def test_currency_exponent_is_exposed_and_supported(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        campaign = _campaign("kwd")
        for currency, spend in (("JPY", 1200), ("KWD", 4500), ("BHD", 1500)):
            created = await client.post(
                "/admin/analytics/campaign-costs",
                headers=headers,
                json={
                    "campaign": campaign,
                    "source": "google",
                    "period_start": "2026-12-01",
                    "period_end": "2026-12-07",
                    "spend_minor": spend,
                    "currency": currency,
                },
            )
            assert created.status_code == 201, created.text
            body = created.json()
            assert body["currency_exponent"] == {
                "JPY": 0,
                "KWD": 3,
                "BHD": 3,
            }[currency]

        report = await client.get(
            "/admin/analytics/campaign-roi?start_date=2026-12-01&end_date=2026-12-07&currency=KWD",
            headers=headers,
        )
        assert report.status_code == 200, report.text
        body = report.json()
        assert body["currency"] == "KWD"
        assert body["currency_exponent"] == 3
        assert body["currency_exponents"]["KWD"] == 3
        assert body["currency_exponents"]["JPY"] == 0

    async def test_date_overflow_returns_422(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        response = await client.get(
            "/admin/analytics/campaign-roi?start_date=9999-12-31&end_date=9999-12-31",
            headers=headers,
        )
        assert response.status_code == 422, response.text

    async def test_cost_routes_require_admin(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_headers = await _session_headers(
            db_session, await _create_user(db_session, role="user")
        )
        for path in (
            "/admin/analytics/campaign-costs",
            "/admin/analytics/campaign-roi",
        ):
            assert (await client.get(path)).status_code == 401
            assert (await client.get(path, headers=user_headers)).status_code == 403
        assert (
            await client.post(
                "/admin/analytics/campaign-costs",
                headers=user_headers,
                json={
                    "campaign": "launch",
                    "period_start": "2026-12-01",
                    "period_end": "2026-12-07",
                    "spend_minor": 1000,
                },
            )
        ).status_code == 403


@pytest.mark.usefixtures("_clean_campaign_rows")
class TestBoundedImport:
    async def test_import_is_atomic_bounded_and_audited(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        campaign = _campaign("import")
        rows = [
            {
                "campaign": campaign,
                "source": "google",
                "period_start": "2026-12-01",
                "period_end": "2026-12-07",
                "spend_minor": 10000,
                "currency": "INR",
                "notes": "search",
            },
            {
                "campaign": campaign,
                "source": "meta",
                "period_start": "2026-12-01",
                "period_end": "2026-12-07",
                "spend_minor": 20000,
                "currency": "INR",
            },
        ]
        imported = await client.post(
            "/admin/analytics/campaign-costs/import",
            headers=headers,
            json={"rows": rows, "reason": "Monthly invoice batch"},
        )
        assert imported.status_code == 201, imported.text
        body = imported.json()
        assert body["created"] == 2
        assert len(body["items"]) == 2
        assert body["batch_id"]

        audits = (
            await db_session.execute(
                select(models.AdminAuditLog).where(
                    models.AdminAuditLog.action == service.AUDIT_ACTION_IMPORTED,
                    models.AdminAuditLog.target_id.in_(
                        [item["id"] for item in body["items"]]
                    ),
                )
            )
        ).scalars().all()
        assert len(audits) == 2
        assert {audit.event_metadata["batch_id"] for audit in audits} == {
            body["batch_id"]
        }

        # One malformed row rejects the entire batch (no partial writes).
        before = (
            await db_session.execute(select(func.count(models.CampaignCost.id)))
        ).scalar_one()
        bad_batch = await client.post(
            "/admin/analytics/campaign-costs/import",
            headers=headers,
            json={
                "rows": [
                    rows[0],
                    {**rows[1], "campaign": "free form with spaces"},
                ]
            },
        )
        assert bad_batch.status_code == 422
        after = (
            await db_session.execute(select(func.count(models.CampaignCost.id)))
        ).scalar_one()
        assert after == before

        # The request body is bounded to 100 rows.
        too_many = await client.post(
            "/admin/analytics/campaign-costs/import",
            headers=headers,
            json={"rows": [rows[0]] * (service.MAX_IMPORT_ROWS + 1)},
        )
        assert too_many.status_code == 422

        extra_field = await client.post(
            "/admin/analytics/campaign-costs/import",
            headers=headers,
            json={"rows": [{**rows[0], "email": "person@example.com"}]},
        )
        assert extra_field.status_code == 422


    async def test_replayed_and_in_batch_duplicate_imports_create_nothing(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        campaign = _campaign("replay")
        rows = [
            {
                "campaign": campaign,
                "source": "google",
                "period_start": "2026-12-01",
                "period_end": "2026-12-07",
                "spend_minor": 10000,
                "currency": "INR",
            },
            {
                "campaign": campaign,
                "source": "meta",
                "period_start": "2026-12-01",
                "period_end": "2026-12-07",
                "spend_minor": 20000,
                "currency": "INR",
            },
        ]
        first = await client.post(
            "/admin/analytics/campaign-costs/import",
            headers=headers,
            json={"rows": rows},
        )
        assert first.status_code == 201, first.text

        replay = await client.post(
            "/admin/analytics/campaign-costs/import",
            headers=headers,
            json={"rows": rows},
        )
        assert replay.status_code == 409, replay.text

        duplicate_in_batch = await client.post(
            "/admin/analytics/campaign-costs/import",
            headers=headers,
            json={
                "rows": [
                    {**rows[0], "campaign": _campaign("batchdup"), "spend_minor": 111},
                    {**rows[0], "campaign": rows[0]["campaign"] + "-unused"},
                ]
            },
        )
        # The two rows above are distinct (different campaign), so this should
        # create two rows; then a batch with an exact duplicate row is rejected.
        assert duplicate_in_batch.status_code == 201, duplicate_in_batch.text

        exact_dup_campaign = _campaign("exactdup")
        exact_row = {
            **rows[0],
            "campaign": exact_dup_campaign,
            "spend_minor": 12345,
        }
        before = (
            await db_session.execute(select(func.count(models.CampaignCost.id)))
        ).scalar_one()
        same_batch = await client.post(
            "/admin/analytics/campaign-costs/import",
            headers=headers,
            json={"rows": [exact_row, {**exact_row, "notes": "different note"}]},
        )
        assert same_batch.status_code == 409, same_batch.text
        after = (
            await db_session.execute(select(func.count(models.CampaignCost.id)))
        ).scalar_one()
        assert after == before

        listed = await client.get(
            f"/admin/analytics/campaign-costs?campaign={campaign}", headers=headers
        )
        assert listed.json()["total"] == 2


@pytest.mark.usefixtures("_clean_campaign_rows")
class TestCampaignRoiReport:
    async def _seed_visible_campaign(
        self,
        db: AsyncSession,
        campaign: str,
        *,
        signups: int = 5,
        paid: int = 5,
        created_at: datetime | None = None,
        currency: str = "INR",
        payment_amount: int = 10000,
    ) -> list[str]:
        user_ids: list[str] = []
        for index in range(signups):
            user_id = await _create_user(db, created_at=created_at)
            user_ids.append(user_id)
            await _seed_signup_attribution(
                db,
                user_id=user_id,
                campaign=campaign,
                source="google",
                created_at=created_at,
            )
            if index < paid:
                await _seed_payment(
                    db,
                    user_id=user_id,
                    amount=payment_amount,
                    currency=currency,
                    created_at=created_at,
                )
        return user_ids

    async def test_report_joins_spend_signups_paid_revenue_and_audits(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        campaign = _campaign("roi")
        user_ids = await self._seed_visible_campaign(
            db_session, campaign, created_at=INSIDE
        )
        first_payment = (
            await db_session.execute(
                select(models.Payment)
                .where(models.Payment.user_id == user_ids[0])
                .limit(1)
            )
        ).scalar_one()
        await _seed_refund(
            db_session,
            payment=first_payment,
            amount=2000,
            created_at=INSIDE + timedelta(days=2),
        )

        created = await client.post(
            "/admin/analytics/campaign-costs",
            headers=headers,
            json={
                "campaign": campaign,
                "source": "google",
                "period_start": "2021-01-05",
                "period_end": "2021-01-15",
                "spend_minor": 50000,
                "currency": "INR",
                "notes": "paid search",
            },
        )
        assert created.status_code == 201, created.text

        response = await client.get(
            f"/admin/analytics/campaign-roi?{REPORT_QUERY}", headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["currency"] == "INR"
        assert body["period"]["days"] == 30
        assert body["minimum_cohort_size"] == service.MIN_COHORT_SIZE
        assert body["attribution"]["model"] == "first_touch"
        assert body["attribution"]["multi_touch"] == "not_inferred"
        assert "first-touch" in body["attribution"]["label"].lower()
        assert any("causal" in caveat.lower() for caveat in body["caveats"])
        assert any("currency" in caveat.lower() for caveat in body["caveats"])

        row = next(item for item in body["rows"] if item["campaign"] == campaign)
        assert row["attribution_model"] == "first_touch"
        assert row["spend_minor"] == 50000
        assert row["attributed_signups"] == 5
        assert row["paid_conversions"] == 5
        assert row["revenue_minor"] == 48000
        assert row["cac_minor"] == 10000
        assert row["roas"] == 0.96
        assert row["payback_months"] == 1.04
        assert row["cost_sources"] == ["google"]
        assert row["acquisition_sources"] == ["google"]
        assert row["suppressed"] is False
        assert row["suppressed_cells"] == []

        totals = body["totals"]
        assert totals["spend_minor"] == 50000
        assert totals["attributed_signups"] == 5
        assert totals["paid_conversions"] == 5
        assert totals["revenue_minor"] == 48000
        assert totals["cac_minor"] == 10000
        assert totals["roas"] == 0.96
        assert totals["payback_months"] == 1.04
        assert totals["suppressed"] is False

        unattributed = body["unattributed"]
        assert unattributed["is_unattributed"] is True
        assert unattributed["label"] == "unattributed"
        assert unattributed["attributed_signups"] == 0
        assert unattributed["paid_conversions"] == 0
        assert unattributed["revenue_minor"] == 0

        serialized = json.dumps(body).lower()
        assert "test_campaign_" not in serialized
        assert "@example.com" not in serialized
        assert "user_agent" not in serialized
        assert "ip_address" not in serialized
        for user_id in user_ids:
            assert user_id.lower() not in serialized

    async def test_small_cohorts_and_unattributed_are_labeled_without_leaks(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        launch = _campaign("launch")
        small = _campaign("small")
        await self._seed_visible_campaign(
            db_session, launch, signups=5, paid=5, created_at=INSIDE
        )
        await self._seed_visible_campaign(
            db_session, small, signups=3, paid=2, created_at=INSIDE
        )
        # Two signups with no stored campaign (one has source only) must stay
        # unattributed; source must never be guessed as a campaign.
        for source in (None, "google"):
            user_id = await _create_user(db_session, created_at=INSIDE)
            await _seed_signup_attribution(
                db_session,
                user_id=user_id,
                campaign=None,
                source=source,
                created_at=INSIDE,
            )
            await _seed_payment(db_session, user_id=user_id, amount=9000, created_at=INSIDE)

        for campaign, spend in ((launch, 50000), (small, 15000)):
            response = await client.post(
                "/admin/analytics/campaign-costs",
                headers=headers,
                json={
                    "campaign": campaign,
                    "source": "meta",
                    "period_start": "2021-01-05",
                    "period_end": "2021-01-15",
                    "spend_minor": spend,
                },
            )
            assert response.status_code == 201, response.text

        response = await client.get(
            f"/admin/analytics/campaign-roi?{REPORT_QUERY}", headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        rows = {row["campaign"]: row for row in body["rows"]}
        assert rows[launch]["attributed_signups"] == 5
        assert rows[launch]["paid_conversions"] == 5
        assert rows[launch]["suppressed"] is False
        assert rows[small]["spend_minor"] == 15000
        assert rows[small]["attributed_signups"] is None
        assert rows[small]["paid_conversions"] is None
        assert rows[small]["revenue_minor"] is None
        assert rows[small]["cac_minor"] is None
        assert rows[small]["roas"] is None
        assert rows[small]["suppressed"] is True
        assert "attributed_signups" in rows[small]["suppressed_cells"]

        # A campaign named from the source alone must not be invented.
        assert "google" not in rows
        unattributed = body["unattributed"]
        assert unattributed["is_unattributed"] is True
        assert unattributed["attributed_signups"] is None
        assert unattributed["paid_conversions"] is None
        assert unattributed["revenue_minor"] is None
        assert unattributed["suppressed"] is True
        assert "unattributed" in body["unattributed"]["reason"].lower()

        # Totals are hidden as soon as any cell is suppressed so subtraction
        # cannot reconstruct a small cohort. Spend itself is non-user spend and
        # remains visible.
        totals = body["totals"]
        assert totals["spend_minor"] == 65000
        assert totals["attributed_signups"] is None
        assert totals["paid_conversions"] is None
        assert totals["revenue_minor"] is None
        assert totals["cac_minor"] is None
        assert totals["roas"] is None
        assert totals["payback_months"] is None
        assert totals["suppressed"] is True
        assert body["suppressed"]["campaigns"] >= 1
        assert body["suppressed"]["unattributed"] == 1
        assert body["suppressed"]["totals_hidden"] is True

    async def test_utc_half_open_range_and_cost_overlap_without_proration(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        campaign = _campaign("range")
        inside = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
        boundary = datetime(2026, 1, 3, 0, 0, tzinfo=timezone.utc)
        user_inside = await _create_user(db_session, created_at=inside)
        await _seed_signup_attribution(
            db_session, user_id=user_inside, campaign=campaign, created_at=inside
        )
        user_boundary = await _create_user(db_session, created_at=boundary)
        await _seed_signup_attribution(
            db_session, user_id=user_boundary, campaign=campaign, created_at=boundary
        )

        # Overlapping entry is included in full; an entry after the range is
        # excluded. There is no day-level proration.
        overlap = await client.post(
            "/admin/analytics/campaign-costs",
            headers=headers,
            json={
                "campaign": campaign,
                "source": "google",
                "period_start": "2026-01-01",
                "period_end": "2026-01-02",
                "spend_minor": 12000,
                "currency": "INR",
            },
        )
        assert overlap.status_code == 201, overlap.text
        outside = await client.post(
            "/admin/analytics/campaign-costs",
            headers=headers,
            json={
                "campaign": campaign,
                "source": "google",
                "period_start": "2026-01-03",
                "period_end": "2026-01-04",
                "spend_minor": 99000,
                "currency": "INR",
            },
        )
        assert outside.status_code == 201, outside.text

        response = await client.get(
            "/admin/analytics/campaign-roi?start_date=2026-01-01&end_date=2026-01-02",
            headers=headers,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["period"]["start"] == "2026-01-01T00:00:00+00:00"
        assert body["period"]["end"] == "2026-01-03T00:00:00+00:00"
        assert body["period"]["start_date"] == "2026-01-01"
        assert body["period"]["end_date"] == "2026-01-02"
        row = next(item for item in body["rows"] if item["campaign"] == campaign)
        assert row["spend_minor"] == 12000
        # Only the in-range signup is counted; 1-4 is suppressed.
        assert row["attributed_signups"] is None
        assert row["suppressed"] is True
        # The boundary signup (2026-01-03T00:00Z) was excluded from the cohort.
        assert body["unattributed"]["attributed_signups"] == 0

        invalid = await client.get(
            "/admin/analytics/campaign-roi?start_date=2026-01-02&end_date=2026-01-01",
            headers=headers,
        )
        assert invalid.status_code == 422

    async def test_currency_isolation_and_excluded_currency_caveat(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        campaign = _campaign("fx")
        await self._seed_visible_campaign(
            db_session, campaign, created_at=INSIDE, currency="INR", payment_amount=10000
        )
        for currency, spend in (("INR", 50000), ("USD", 10000)):
            created = await client.post(
                "/admin/analytics/campaign-costs",
                headers=headers,
                json={
                    "campaign": campaign,
                    "source": "google",
                    "period_start": "2021-01-05",
                    "period_end": "2021-01-15",
                    "spend_minor": spend,
                    "currency": currency,
                },
            )
            assert created.status_code == 201, created.text

        inr = await client.get(
            f"/admin/analytics/campaign-roi?{REPORT_QUERY}&currency=INR",
            headers=headers,
        )
        assert inr.status_code == 200, inr.text
        inr_body = inr.json()
        assert inr_body["currency"] == "INR"
        assert "INR" in inr_body["available_currencies"]
        assert "USD" in inr_body["available_currencies"]
        inr_row = next(item for item in inr_body["rows"] if item["campaign"] == campaign)
        assert inr_row["spend_minor"] == 50000
        assert inr_row["revenue_minor"] == 50000
        assert inr_row["currency"] == "INR"

        usd = await client.get(
            f"/admin/analytics/campaign-roi?{REPORT_QUERY}&currency=USD",
            headers=headers,
        )
        assert usd.status_code == 200, usd.text
        usd_body = usd.json()
        assert usd_body["currency"] == "USD"
        usd_row = next(item for item in usd_body["rows"] if item["campaign"] == campaign)
        assert usd_row["spend_minor"] == 10000
        # INR payments are excluded from the USD report; no FX conversion.
        assert usd_row["paid_conversions"] == 0
        assert usd_row["revenue_minor"] == 0
        assert usd_row["roas"] == 0.0
        assert "FX" in usd_body["definitions"]["currency"]

    async def test_consented_trial_attribution_is_used_as_first_touch_fallback(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        campaign = _campaign("trial")
        for _ in range(service.MIN_COHORT_SIZE):
            user_id = await _create_user(db_session, created_at=INSIDE)
            await _seed_trial_attribution(
                db_session,
                user_id=user_id,
                campaign=campaign,
                source="google",
                consent_granted=True,
                trial_started_at=INSIDE,
            )
        response = await client.get(
            f"/admin/analytics/campaign-roi?{REPORT_QUERY}", headers=headers
        )
        assert response.status_code == 200, response.text
        row = next(
            item for item in response.json()["rows"] if item["campaign"] == campaign
        )
        assert row["attributed_signups"] == 5
        assert row["attribution_model"] == "first_touch"

    async def test_no_cost_small_campaign_is_dropped_without_label_leak(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        campaign = _campaign("nocostsmall")
        for _ in range(3):
            user_id = await _create_user(db_session, created_at=INSIDE)
            await _seed_signup_attribution(
                db_session,
                user_id=user_id,
                campaign=campaign,
                source="secret-source",
                created_at=INSIDE,
            )
        response = await client.get(
            f"/admin/analytics/campaign-roi?{REPORT_QUERY}", headers=headers
        )
        assert response.status_code == 200, response.text
        serialized = response.text.lower()
        assert campaign.lower() not in serialized
        assert "secret-source" not in serialized
        body = response.json()
        assert campaign not in {row["campaign"] for row in body["rows"]}
        assert body["suppressed"]["campaigns"] >= 1
        assert body["suppressed"]["totals_hidden"] is True
        assert body["totals"]["suppressed"] is True
        assert body["totals"]["attributed_signups"] is None

    async def test_signup_without_campaign_does_not_fall_through_to_trial_campaign(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        trial_campaign = _campaign("latertrial")
        for _ in range(service.MIN_COHORT_SIZE):
            user_id = await _create_user(db_session, created_at=INSIDE)
            await _seed_signup_attribution(
                db_session,
                user_id=user_id,
                campaign=None,
                source="google",
                created_at=INSIDE,
            )
            await _seed_trial_attribution(
                db_session,
                user_id=user_id,
                campaign=trial_campaign,
                source="google",
                consent_granted=True,
                trial_started_at=INSIDE,
            )
        response = await client.get(
            f"/admin/analytics/campaign-roi?{REPORT_QUERY}", headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert trial_campaign not in {row["campaign"] for row in body["rows"]}
        assert body["unattributed"]["attributed_signups"] == 5
        assert body["unattributed"]["is_unattributed"] is True

    async def test_no_spend_cac_is_none_and_cost_range_overlap_is_flagged(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        organic_campaign = _campaign("organic")
        await self._seed_visible_campaign(
            db_session,
            organic_campaign,
            signups=5,
            paid=5,
            created_at=INSIDE,
            payment_amount=10000,
        )
        response = await client.get(
            f"/admin/analytics/campaign-roi?{REPORT_QUERY}", headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        organic = next(
            row for row in body["rows"] if row["campaign"] == organic_campaign
        )
        assert organic["cac_minor"] is None
        assert organic["roas"] is None
        assert organic["payback_months"] is None
        assert body["totals"]["cac_minor"] is None

        range_campaign = _campaign("overlap")
        await self._seed_visible_campaign(
            db_session,
            range_campaign,
            signups=5,
            paid=5,
            created_at=datetime(2021, 1, 12, 12, 0, tzinfo=timezone.utc),
            payment_amount=10000,
        )
        created = await client.post(
            "/admin/analytics/campaign-costs",
            headers=headers,
            json={
                "campaign": range_campaign,
                "source": "google",
                "period_start": "2021-01-01",
                "period_end": "2021-01-20",
                "spend_minor": 30000,
                "currency": "INR",
            },
        )
        assert created.status_code == 201, created.text
        ranged = await client.get(
            "/admin/analytics/campaign-roi?start_date=2021-01-10&end_date=2021-01-15",
            headers=headers,
        )
        assert ranged.status_code == 200, ranged.text
        ranged_body = ranged.json()
        row = next(
            item for item in ranged_body["rows"] if item["campaign"] == range_campaign
        )
        assert row["cost_period_extends_outside_range"] is True
        assert row["cost_entries_extending_outside_range"] == 1
        assert row["spend_minor_entries_extending_outside_range"] == 30000
        assert ranged_body["range_overlap"]["cost_entries_extending_outside_range"] == 1
        assert ranged_body["range_overlap"]["spend_minor_entries_extending_outside_range"] == 30000
        assert any(
            "differenc" in caveat.lower() for caveat in ranged_body["caveats"]
        )
