"""Weekly one-time 7-day Pro pass contract and lifecycle regressions."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.payment_service as payment_service_module
from app.core.config import settings
from app.services.payment_service import PaymentService


def _configure_weekly(monkeypatch: pytest.MonkeyPatch, amount: int = 1300) -> None:
    monkeypatch.setattr(settings, "DODO_MODE", "test")
    monkeypatch.setattr(settings, "DODO_TEST_API_KEY", "test-api-key")
    monkeypatch.setattr(settings, "DODO_TEST_WEBHOOK_KEY", "test-webhook-key")
    monkeypatch.setattr(settings, "DODO_TEST_BUSINESS_ID", "biz_test")
    monkeypatch.setattr(settings, "DODO_TEST_PRODUCT_WEEKLY", "p_test_weekly")
    monkeypatch.setattr(settings, "WEEKLY_AMOUNT_MINOR", amount)


def _signed_headers(payload: bytes, secret: bytes, *, webhook_id: str) -> dict[str, str]:
    sent_at = str(int(time.time()))
    digest = hmac.new(
        secret, webhook_id.encode() + b"." + sent_at.encode() + b"." + payload, hashlib.sha256,
    ).digest()
    return {
        "webhook-id": webhook_id,
        "webhook-timestamp": sent_at,
        "webhook-signature": f"v1,{base64.b64encode(digest).decode()}",
    }


class FakeProvider:
    available = True

    def __init__(self, state: dict[str, dict[str, Any]] | None = None):
        self.state = state or {}
        self.calls: list[tuple[str, str]] = []
        self.create_checkout_session = AsyncMock(return_value={
            "session_id": f"sess_new_{uuid.uuid4().hex}",
            "checkout_url": "https://checkout.dodopayments.com/weekly-test",
        })
        self.update_subscription = AsyncMock(return_value={"cancel_at_next_billing_date": True})

    async def get_checkout_session(self, session_id: str) -> dict[str, Any]:
        self.calls.append(("checkout", session_id))
        return self.state["checkout"]

    async def get_payment(self, payment_id: str) -> dict[str, Any]:
        self.calls.append(("payment", payment_id))
        return self.state["payment"]

    async def get_subscription(self, subscription_id: str) -> dict[str, Any]:
        raise AssertionError(f"one-time weekly checkout must not read recurring subscription {subscription_id}")


async def _insert_weekly_intent(
    db: AsyncSession,
    *,
    status: str = "checkout_pending",
    period_end: datetime | None = None,
    provider_subscription_id: str | None = None,
    quoted_amount: int = 1300,
) -> dict[str, str]:
    user_id, intent_id = str(uuid.uuid4()), str(uuid.uuid4())
    checkout_id = f"sess_test_{intent_id}"
    email = f"test_{user_id.replace('-', '')}@example.com"
    await db.execute(text(
        "INSERT INTO users (id, email, name, email_verified, subscription_plan, subscription_status, "
        "subscription_id, trial_used) VALUES (:id, :email, 'Weekly Pass Test', true, 'free', "
        "'checkout_pending', :intent_id, false)"
    ), {"id": user_id, "email": email, "intent_id": intent_id})
    await db.execute(text(
        "INSERT INTO subscriptions (id, user_id, provider, provider_subscription_id, "
        "provider_checkout_session_id, provider_product_id, quoted_amount, quoted_tax_inclusive, "
        "discount_percent, plan_id, status, current_period_start, current_period_end) "
        "VALUES (:id, :user_id, 'dodo', :subscription_id, :checkout_id, 'p_test_weekly', "
        ":amount, true, 0, 'weekly', :status, NOW(), :period_end)"
    ), {
        "id": intent_id, "user_id": user_id, "subscription_id": provider_subscription_id,
        "checkout_id": checkout_id, "amount": quoted_amount, "status": status,
        "period_end": period_end,
    })
    await db.commit()
    return {
        "user_id": user_id, "intent_id": intent_id, "checkout_id": checkout_id, "email": email,
    }


async def _insert_active_weekly(
    db: AsyncSession,
    *,
    period_end: datetime,
    pointer: bool = True,
) -> dict[str, str]:
    user_id, intent_id = str(uuid.uuid4()), str(uuid.uuid4())
    email = f"test_{user_id.replace('-', '')}@example.com"
    await db.execute(text(
        "INSERT INTO users (id, email, name, email_verified, subscription_plan, subscription_status, "
        "subscription_id, trial_used) VALUES (:id, :email, 'Weekly Active Test', true, 'weekly', "
        "'active', :intent_id, false)"
    ), {"id": user_id, "email": email, "intent_id": intent_id if pointer else None})
    await db.execute(text(
        "INSERT INTO subscriptions (id, user_id, provider, provider_checkout_session_id, "
        "provider_product_id, quoted_amount, quoted_tax_inclusive, discount_percent, plan_id, "
        "status, current_period_start, current_period_end) "
        "VALUES (:id, :user_id, 'dodo', :checkout_id, 'p_test_weekly', 1300, true, 0, 'weekly', "
        "'active', NOW(), :period_end)"
    ), {
        "id": intent_id, "user_id": user_id, "checkout_id": f"sess_test_{intent_id}",
        "period_end": period_end,
    })
    await db.commit()
    return {"user_id": user_id, "intent_id": intent_id, "email": email}


def _weekly_provider_state(
    user_id: str, intent_id: str, checkout_id: str, *, amount: int = 1300,
) -> dict[str, dict[str, Any]]:
    email = f"test_{user_id.replace('-', '')}@example.com"
    payment_id = f"pay_test_{intent_id}"
    metadata = {
        "latexy_intent_id": intent_id,
        "latexy_user_id": user_id,
        "latexy_plan_id": "weekly",
        "latexy_tax_inclusive": "true",
    }
    customer = {"customer_id": f"cus_test_{intent_id}", "email": email}
    return {
        "checkout": {
            "id": checkout_id,
            "customer_email": email,
            "payment_id": payment_id,
            "payment_status": "succeeded",
        },
        "payment": {
            "payment_id": payment_id,
            "status": "succeeded",
            "currency": "INR",
            "total_amount": amount,
            "tax": 0,
            "customer": dict(customer),
            "metadata": dict(metadata),
            "checkout_session_id": checkout_id,
            "subscription_ids": [],
            "subscription_id": None,
            "product_cart": [{"product_id": "p_test_weekly", "quantity": 1}],
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
    }


def _stub_reconcile_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PaymentService, "_acquire_reconcile_lock", AsyncMock(return_value="lock-token"))
    monkeypatch.setattr(PaymentService, "_release_reconcile_lock", AsyncMock())
    monkeypatch.setattr(PaymentService, "_acquire_reconcile_cooldown", AsyncMock(return_value=True))


def test_weekly_period_delta_is_seven_days(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SUBSCRIPTION_PLANS", {
        **settings.SUBSCRIPTION_PLANS,
        "weekly": {
            **settings.SUBSCRIPTION_PLANS["weekly"],
            "interval": "month",
            "access_days": 30,
            "purchase_type": "subscription",
        },
    })
    assert PaymentService()._period_delta("weekly") == timedelta(days=7)


@pytest.mark.asyncio
async def test_weekly_reconciliation_grants_7_day_pass_and_is_idempotent(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_weekly(monkeypatch)
    fixture = await _insert_weekly_intent(db_session)
    _stub_reconcile_lock(monkeypatch)
    state = _weekly_provider_state(
        fixture["user_id"], fixture["intent_id"], fixture["checkout_id"],
    )
    provider = FakeProvider(state)
    service = PaymentService(provider=provider)  # type: ignore[arg-type]

    started = datetime.now(timezone.utc)
    result = await service.reconcile_checkout(db_session, fixture["user_id"])
    finished = datetime.now(timezone.utc)

    assert result["success"] is True
    assert result["status"] == "reconciled"
    assert result["planId"] == "weekly"
    assert result["subscriptionId"] is None
    period_end = datetime.fromisoformat(result["currentPeriodEnd"])
    if period_end.tzinfo is None:
        period_end = period_end.replace(tzinfo=timezone.utc)
    assert started + timedelta(days=6, hours=23) < period_end <= finished + timedelta(days=7, minutes=1)
    assert provider.calls == [
        ("checkout", fixture["checkout_id"]),
        ("payment", state["payment"]["payment_id"]),
    ]
    user = (await db_session.execute(text(
        "SELECT subscription_plan, subscription_status, subscription_id FROM users WHERE id=:id"
    ), {"id": fixture["user_id"]})).one()
    assert tuple(user) == ("weekly", "active", fixture["intent_id"])
    subscription = (await db_session.execute(text(
        "SELECT status, provider_subscription_id, current_period_end, provider_product_id "
        "FROM subscriptions WHERE id=:id"
    ), {"id": fixture["intent_id"]})).one()
    assert subscription.status == "active"
    assert subscription.provider_subscription_id is None
    assert subscription.current_period_end is not None
    assert subscription.provider_product_id == "p_test_weekly"
    assert await db_session.scalar(text(
        "SELECT COUNT(*) FROM payments WHERE provider_payment_id=:id"
    ), {"id": state["payment"]["payment_id"]}) == 1

    duplicate = await service.reconcile_checkout(db_session, fixture["user_id"])
    assert duplicate["success"] is True
    assert duplicate["status"] == "reconciled"
    assert duplicate["currentPeriodEnd"] == result["currentPeriodEnd"]
    assert len(provider.calls) == 2
    assert await db_session.scalar(text(
        "SELECT COUNT(*) FROM payments WHERE provider_payment_id=:id"
    ), {"id": state["payment"]["payment_id"]}) == 1
    stored_period_end = await db_session.scalar(text(
        "SELECT current_period_end FROM subscriptions WHERE id=:id"
    ), {"id": fixture["intent_id"]})
    if stored_period_end.tzinfo is None:
        stored_period_end = stored_period_end.replace(tzinfo=timezone.utc)
    assert stored_period_end == period_end


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation",
    ["missing_cart", "wrong_product", "wrong_amount", "wrong_customer", "recurring_subscription_ids", "subscription_id"],
)
async def test_weekly_reconciliation_requires_direct_one_time_payment_and_rejects_recurring_ids(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mutation: str,
) -> None:
    _configure_weekly(monkeypatch)
    fixture = await _insert_weekly_intent(db_session)
    _stub_reconcile_lock(monkeypatch)
    state = _weekly_provider_state(
        fixture["user_id"], fixture["intent_id"], fixture["checkout_id"],
    )
    if mutation == "missing_cart":
        state["payment"]["product_cart"] = None
    elif mutation == "wrong_product":
        state["payment"]["product_cart"][0]["product_id"] = "p_test_other"
    elif mutation == "wrong_amount":
        state["payment"]["total_amount"] = 1
    elif mutation == "wrong_customer":
        state["payment"]["customer"]["email"] = "other@example.com"
    elif mutation == "recurring_subscription_ids":
        state["payment"]["subscription_ids"] = [f"sub_{fixture['intent_id']}"]
    else:
        state["payment"]["subscription_id"] = f"sub_{fixture['intent_id']}"
    provider = FakeProvider(state)
    service = PaymentService(provider=provider)  # type: ignore[arg-type]

    result = await service.reconcile_checkout(db_session, fixture["user_id"])

    assert result["success"] is False
    assert result["status"] == "unavailable"
    assert provider.calls == [
        ("checkout", fixture["checkout_id"]),
        ("payment", state["payment"]["payment_id"]),
    ]
    assert await db_session.scalar(text(
        "SELECT COUNT(*) FROM payments WHERE provider_payment_id=:id"
    ), {"id": state["payment"]["payment_id"]}) == 0
    user = (await db_session.execute(text(
        "SELECT subscription_plan, subscription_status FROM users WHERE id=:id"
    ), {"id": fixture["user_id"]})).one()
    assert tuple(user) == ("free", "checkout_pending")
    subscription = (await db_session.execute(text(
        "SELECT status, provider_subscription_id FROM subscriptions WHERE id=:id"
    ), {"id": fixture["intent_id"]})).one()
    assert tuple(subscription) == ("checkout_pending", None)


@pytest.mark.asyncio
async def test_weekly_signed_webhook_grants_7_days_and_deduplicates(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_weekly(monkeypatch)
    secret = b"weekly-webhook-integration-secret"
    monkeypatch.setattr(settings, "DODO_TEST_WEBHOOK_KEY", "whsec_" + base64.b64encode(secret).decode())
    fixture = await _insert_weekly_intent(db_session)
    payment_id = f"pay_test_{fixture['intent_id']}"
    payload = {
        "business_id": "biz_test",
        "type": "payment.succeeded",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data": {
            "payload_type": "Payment",
            "payment_id": payment_id,
            "status": "succeeded",
            "currency": "INR",
            "total_amount": 1300,
            "tax": 0,
            "customer": {
                "customer_id": f"cus_test_{fixture['intent_id']}",
                "email": fixture["email"],
            },
            "metadata": {
                "latexy_intent_id": fixture["intent_id"],
                "latexy_user_id": fixture["user_id"],
                "latexy_plan_id": "weekly",
                "latexy_tax_inclusive": "true",
            },
            "checkout_session_id": fixture["checkout_id"],
            "product_cart": [{"product_id": "p_test_weekly", "quantity": 1}],
        },
    }
    raw = json.dumps(payload).encode()
    service = PaymentService()

    first = await service.handle_webhook(
        db_session, raw, _signed_headers(raw, secret, webhook_id=f"evt_test_{fixture['intent_id']}"),
    )
    second = await service.handle_webhook(
        db_session, raw, _signed_headers(raw, secret, webhook_id=f"evt_test_{fixture['intent_id']}"),
    )

    assert first == {"success": True}
    assert second == {"success": True, "duplicate": True}
    user = (await db_session.execute(text(
        "SELECT subscription_plan, subscription_status, subscription_id FROM users WHERE id=:id"
    ), {"id": fixture["user_id"]})).one()
    assert tuple(user) == ("weekly", "active", fixture["intent_id"])
    subscription = (await db_session.execute(text(
        "SELECT status, provider_subscription_id, current_period_start, current_period_end "
        "FROM subscriptions WHERE id=:id"
    ), {"id": fixture["intent_id"]})).one()
    assert subscription.status == "active"
    assert subscription.provider_subscription_id is None
    assert subscription.current_period_end is not None
    period_end = subscription.current_period_end
    if period_end.tzinfo is None:
        period_end = period_end.replace(tzinfo=timezone.utc)
    period_start = subscription.current_period_start
    if period_start.tzinfo is None:
        period_start = period_start.replace(tzinfo=timezone.utc)
    assert period_end - period_start == timedelta(days=7)
    assert await db_session.scalar(text(
        "SELECT COUNT(*) FROM payments WHERE provider_payment_id=:id"
    ), {"id": payment_id}) == 1

    # A second distinct delivery of the same payment must still not extend the pass.
    distinct = await service.handle_webhook(
        db_session, raw, _signed_headers(raw, secret, webhook_id=f"evt_test_again_{fixture['intent_id']}"),
    )
    assert distinct == {"success": True}
    stored_end = await db_session.scalar(text(
        "SELECT current_period_end FROM subscriptions WHERE id=:id"
    ), {"id": fixture["intent_id"]})
    if stored_end.tzinfo is None:
        stored_end = stored_end.replace(tzinfo=timezone.utc)
    assert stored_end == period_end
    assert await db_session.scalar(text(
        "SELECT COUNT(*) FROM payments WHERE provider_payment_id=:id"
    ), {"id": payment_id}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("recurring_field", ["subscription_id", "subscription_ids"])
async def test_weekly_payment_webhook_rejects_recurring_subscription_ids(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, recurring_field: str,
) -> None:
    _configure_weekly(monkeypatch)
    fixture = await _insert_weekly_intent(db_session)
    payment_id = f"pay_test_{fixture['intent_id']}"
    data: dict[str, Any] = {
        "payload_type": "Payment",
        "payment_id": payment_id,
        "status": "succeeded",
        "currency": "INR",
        "total_amount": 1300,
        "tax": 0,
        "customer": {"customer_id": f"cus_test_{fixture['intent_id']}"},
        "metadata": {
            "latexy_intent_id": fixture["intent_id"],
            "latexy_user_id": fixture["user_id"],
            "latexy_plan_id": "weekly",
            "latexy_tax_inclusive": "true",
        },
        "checkout_session_id": fixture["checkout_id"],
        "product_cart": [{"product_id": "p_test_weekly", "quantity": 1}],
    }
    data[recurring_field] = (
        [f"sub_{fixture['intent_id']}"] if recurring_field == "subscription_ids"
        else f"sub_{fixture['intent_id']}"
    )

    result = await PaymentService()._handle_payment_succeeded(
        db_session, data, {"timestamp": datetime.now(timezone.utc).isoformat()},
    )

    assert result["success"] is False
    assert result["error"] == "One-time payment does not match a one-time checkout"
    assert await db_session.scalar(text(
        "SELECT COUNT(*) FROM payments WHERE provider_payment_id=:id"
    ), {"id": payment_id}) == 0
    user = (await db_session.execute(text(
        "SELECT subscription_plan, subscription_status FROM users WHERE id=:id"
    ), {"id": fixture["user_id"]})).one()
    assert tuple(user) == ("free", "checkout_pending")
    assert await db_session.scalar(text(
        "SELECT status FROM subscriptions WHERE id=:id"
    ), {"id": fixture["intent_id"]}) == "checkout_pending"


@pytest.mark.asyncio
async def test_weekly_partial_refund_keeps_access_and_full_refund_revokes(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = await _insert_active_weekly(
        db_session, period_end=datetime.now(timezone.utc) + timedelta(days=5),
    )
    payment_id = f"pay_test_{fixture['intent_id']}"
    payment_row_id = str(uuid.uuid4())
    await db_session.execute(text(
        "INSERT INTO payments (id, user_id, subscription_id, provider, provider_payment_id, amount, currency, status) "
        "VALUES (:id, :user_id, :subscription_id, 'dodo', :payment_id, 1300, 'INR', 'paid')"
    ), {
        "id": payment_row_id, "user_id": fixture["user_id"],
        "subscription_id": fixture["intent_id"], "payment_id": payment_id,
    })
    await db_session.commit()
    reverse_paid_payment = AsyncMock()
    monkeypatch.setattr(payment_service_module.referral_service, "reverse_paid_payment", reverse_paid_payment)
    service = PaymentService()

    partial = await service._handle_refund_event(
        db_session, "refund.succeeded",
        {
            "refund_id": f"ref_partial_{fixture['intent_id']}",
            "payment_id": payment_id,
            "amount": 500,
            "currency": "INR",
            "status": "succeeded",
        },
    )

    assert partial == {"success": True}
    assert await db_session.scalar(text(
        "SELECT status FROM payments WHERE id=:id"
    ), {"id": payment_row_id}) == "partially_refunded"
    assert await db_session.scalar(text(
        "SELECT status FROM subscriptions WHERE id=:id"
    ), {"id": fixture["intent_id"]}) == "active"
    user = (await db_session.execute(text(
        "SELECT subscription_plan, subscription_status, subscription_id FROM users WHERE id=:id"
    ), {"id": fixture["user_id"]})).one()
    assert tuple(user) == ("weekly", "active", fixture["intent_id"])
    assert reverse_paid_payment.await_count == 0

    remaining = await service._handle_refund_event(
        db_session, "refund.succeeded",
        {
            "refund_id": f"ref_full_{fixture['intent_id']}",
            "payment_id": payment_id,
            "amount": 800,
            "currency": "INR",
            "status": "succeeded",
        },
    )

    assert remaining == {"success": True}
    assert await db_session.scalar(text(
        "SELECT status FROM payments WHERE id=:id"
    ), {"id": payment_row_id}) == "refunded"
    assert await db_session.scalar(text(
        "SELECT status FROM subscriptions WHERE id=:id"
    ), {"id": fixture["intent_id"]}) == "refunded"
    user = (await db_session.execute(text(
        "SELECT subscription_plan, subscription_status, subscription_id FROM users WHERE id=:id"
    ), {"id": fixture["user_id"]})).one()
    assert tuple(user) == ("free", "refunded", None)
    assert reverse_paid_payment.await_count == 1


@pytest.mark.asyncio
async def test_lapsed_weekly_pass_is_expired_and_repurchase_is_allowed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_weekly(monkeypatch)
    fixture = await _insert_active_weekly(
        db_session, period_end=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    provider = FakeProvider()
    service = PaymentService(provider=provider)  # type: ignore[arg-type]
    monkeypatch.setattr("app.services.plan_catalog_service.plan_catalog_service.require_new_purchase", AsyncMock())
    monkeypatch.setattr(service, "_acquire_checkout_lock", AsyncMock(return_value="checkout-lease"))
    monkeypatch.setattr(service, "_release_checkout_lock", AsyncMock())

    result = await service.create_subscription(
        db_session, fixture["user_id"], "weekly", fixture["email"], "Weekly Pass Test",
        billing_period="weekly",
    )

    assert result["success"] is True
    assert result["short_url"] == "https://checkout.dodopayments.com/weekly-test"
    assert provider.create_checkout_session.await_count == 1
    payload = provider.create_checkout_session.await_args.args[0]
    assert payload["product_cart"] == [{"product_id": "p_test_weekly", "quantity": 1}]
    old = (await db_session.execute(text(
        "SELECT status, cancelled_at FROM subscriptions WHERE id=:id"
    ), {"id": fixture["intent_id"]})).one()
    assert old.status == "expired"
    assert old.cancelled_at is not None
    rows = (await db_session.execute(text(
        "SELECT id, status, plan_id FROM subscriptions WHERE user_id=:user_id"
    ), {"user_id": fixture["user_id"]})).all()
    by_id = {str(row.id): row for row in rows}
    assert set(by_id) != {fixture["intent_id"]}
    assert by_id[fixture["intent_id"]].status == "expired"
    new_rows = [row for row in rows if str(row.id) != fixture["intent_id"]]
    assert len(new_rows) == 1
    assert new_rows[0].status == "checkout_pending"
    assert new_rows[0].plan_id == "weekly"
    new_intent_id = str(new_rows[0].id)
    user = (await db_session.execute(text(
        "SELECT subscription_plan, subscription_status, subscription_id FROM users WHERE id=:id"
    ), {"id": fixture["user_id"]})).one()
    assert user.subscription_status == "checkout_pending"
    assert str(user.subscription_id) == new_intent_id


@pytest.mark.asyncio
async def test_lapsed_weekly_pass_free_downgrade_does_not_call_dodo(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = await _insert_active_weekly(
        db_session, period_end=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    provider = FakeProvider()
    service = PaymentService(provider=provider)  # type: ignore[arg-type]

    result = await service.create_subscription(
        db_session, fixture["user_id"], "free", fixture["email"], "Weekly Pass Test",
    )

    assert result == {"success": True, "message": "Free plan activated"}
    provider.update_subscription.assert_not_awaited()
    assert await db_session.scalar(text(
        "SELECT status FROM subscriptions WHERE id=:id"
    ), {"id": fixture["intent_id"]}) == "expired"
    user = (await db_session.execute(text(
        "SELECT subscription_plan, subscription_status, subscription_id FROM users WHERE id=:id"
    ), {"id": fixture["user_id"]})).one()
    assert tuple(user) == ("free", "inactive", None)


@pytest.mark.asyncio
async def test_active_weekly_pass_free_downgrade_keeps_access_and_never_calls_dodo(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = await _insert_active_weekly(
        db_session, period_end=datetime.now(timezone.utc) + timedelta(days=3),
    )
    provider = FakeProvider()
    service = PaymentService(provider=provider)  # type: ignore[arg-type]

    result = await service.create_subscription(
        db_session, fixture["user_id"], "free", fixture["email"], "Weekly Pass Test",
    )

    assert result["success"] is False
    assert "Cancel your paid subscription" in result["error"]
    provider.update_subscription.assert_not_awaited()
    sub = (await db_session.execute(text(
        "SELECT status, cancelled_at FROM subscriptions WHERE id=:id"
    ), {"id": fixture["intent_id"]})).one()
    assert tuple(sub) == ("active", None)
    user = (await db_session.execute(text(
        "SELECT subscription_plan, subscription_status, subscription_id FROM users WHERE id=:id"
    ), {"id": fixture["user_id"]})).one()
    assert tuple(user) == ("weekly", "active", fixture["intent_id"])


@pytest.mark.asyncio
async def test_lapsed_weekly_effective_plan_is_free_for_routes_and_workers(
    db_session: AsyncSession,
) -> None:
    from app.api import developer_routes, job_routes, public_api_routes
    from app.services.entitlement_service import entitlement_service

    expired = await _insert_active_weekly(
        db_session, period_end=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    active = await _insert_active_weekly(
        db_session, period_end=datetime.now(timezone.utc) + timedelta(days=3),
    )

    assert await entitlement_service.resolve_effective_plan_id(expired["user_id"]) == "free"
    assert await entitlement_service.resolve_effective_plan_id(active["user_id"]) == "weekly"
    assert await developer_routes._get_user_plan(db_session, expired["user_id"]) == "free"
    assert await developer_routes._get_user_plan(db_session, active["user_id"]) == "weekly"
    assert await public_api_routes._get_plan_id(db_session, expired["user_id"]) == "free"
    assert await public_api_routes._get_plan_id(db_session, active["user_id"]) == "weekly"
    assert await job_routes._resolve_user_plan(db_session, expired["user_id"]) == "free"
    assert await job_routes._resolve_user_plan(db_session, active["user_id"]) == "weekly"

    # Worker sync path applies the same fixed-term expiry rule.
    assert entitlement_service.sync_has_feature("analytics", "weekly", user_id=active["user_id"]) is True
    assert entitlement_service.sync_has_feature("analytics", "weekly", user_id=expired["user_id"]) is False


@pytest.mark.asyncio
async def test_weekly_cancel_explains_automatic_end_without_calling_dodo(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    period_end = datetime.now(timezone.utc) + timedelta(days=4)
    fixture = await _insert_active_weekly(db_session, period_end=period_end)
    provider = FakeProvider()
    service = PaymentService(provider=provider)  # type: ignore[arg-type]

    result = await service.cancel_subscription(db_session, fixture["user_id"])

    assert result["success"] is True
    assert "does not auto-renew" in result["message"]
    assert "ends automatically" in result["message"]
    assert period_end.date().isoformat() in result["message"]
    provider.update_subscription.assert_not_awaited()
    sub = (await db_session.execute(text(
        "SELECT status, cancelled_at FROM subscriptions WHERE id=:id"
    ), {"id": fixture["intent_id"]})).one()
    assert tuple(sub) == ("active", None)
    user = (await db_session.execute(text(
        "SELECT subscription_plan, subscription_status, subscription_id FROM users WHERE id=:id"
    ), {"id": fixture["user_id"]})).one()
    assert tuple(user) == ("weekly", "active", fixture["intent_id"])
