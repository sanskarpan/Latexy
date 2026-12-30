"""Provider billing-country capture on payments (#2107)."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.services.payment_service import PaymentService
from test.test_billing_correctness import _insert_test_intent, _signed_headers
from test.test_dodo_checkout_reconcile import (
    FakeProvider,
    _configure_test_billing,
    _insert_pending_checkout,
    _provider_state,
    _stub_reconcile_lock,
)


async def _payment_country(db: AsyncSession, provider_payment_id: str):
    return await db.scalar(
        text("SELECT billing_country FROM payments WHERE provider_payment_id=:pid"),
        {"pid": provider_payment_id},
    )


def _payment_payload(
    *,
    user_id: str,
    intent_id: str,
    checkout_id: str,
    subscription_id: str,
    payment_id: str,
    billing: Any = None,
    include_billing: bool = True,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "payload_type": "Payment",
        "payment_id": payment_id,
        "status": "succeeded",
        "currency": "INR",
        "total_amount": 59900,
        "tax": 5490,
        "customer": {"customer_id": f"cus_test_{intent_id}", "email": "customer@example.com"},
        "metadata": {
            "latexy_intent_id": intent_id,
            "latexy_user_id": user_id,
            "latexy_plan_id": "pro",
            "latexy_tax_inclusive": "true",
        },
        "checkout_session_id": checkout_id,
        "subscription_id": subscription_id,
        "product_cart": [{"product_id": "p_test_pro", "quantity": 1}],
        "payment_method": "card",
    }
    if include_billing:
        payload["billing"] = billing
    return payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("billing", "include_billing", "expected"),
    [
        ({"country": "in"}, True, "IN"),
        (
            {
                "country": "US",
                "card_issuing_country": "IN",
                "city": "Secret City",
                "state": "Secret State",
                "street": "1 Secret Street",
                "zipcode": "999999",
                "tax_id": "SECRET-TAX-ID",
                "name": "Secret Name",
            },
            True,
            "US",
        ),
        ({"card_issuing_country": "US", "city": "Secret City"}, True, None),
        ({"country": "USA"}, True, None),
        ({"country": "XX"}, True, None),
        ({"country": 7}, True, None),
        ("not-a-dict", True, None),
        (None, True, None),
        (None, False, None),
    ],
)
async def test_payment_succeeded_captures_only_valid_provider_billing_country(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    billing: Any,
    include_billing: bool,
    expected: str | None,
) -> None:
    monkeypatch.setattr(settings, "DODO_TEST_PRODUCT_PRO_MONTHLY", "p_test_pro")
    user_id, intent_id, checkout_id, subscription_id = await _insert_test_intent(db_session)
    payment_id = f"pay_test_{uuid.uuid4().hex}"
    payload = _payment_payload(
        user_id=user_id,
        intent_id=intent_id,
        checkout_id=checkout_id,
        subscription_id=subscription_id,
        payment_id=payment_id,
        billing=billing,
        include_billing=include_billing,
    )

    result = await PaymentService()._handle_payment_succeeded(
        db_session,
        payload,
        {"timestamp": datetime.now(timezone.utc).isoformat()},
    )

    assert result == {"success": True}
    assert await _payment_country(db_session, payment_id) == expected
    # Sensitive payment fields are never stored on the payment row.
    row = (
        await db_session.execute(
            text(
                "SELECT row_to_json(p)::text FROM payments p WHERE provider_payment_id=:pid"
            ),
            {"pid": payment_id},
        )
    ).scalar_one()
    assert "Secret City" not in row
    assert "SECRET-TAX-ID" not in row
    assert "customer@example.com" not in row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("billing", "include_billing", "expected"),
    [
        ({"country": "br", "card_issuing_country": "US"}, True, "BR"),
        ({"country": "USA"}, True, None),
        (None, False, None),
    ],
)
async def test_signed_payment_webhook_persists_normalized_billing_country(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    billing: Any,
    include_billing: bool,
    expected: str | None,
) -> None:
    secret = b"dodo-billing-country-webhook-secret"
    monkeypatch.setattr(settings, "DODO_MODE", "test")
    monkeypatch.setattr(
        settings,
        "DODO_TEST_WEBHOOK_KEY",
        "whsec_" + base64.b64encode(secret).decode(),
    )
    monkeypatch.setattr(settings, "DODO_TEST_PRODUCT_PRO_MONTHLY", "p_test_pro")
    user_id, intent_id, checkout_id, subscription_id = await _insert_test_intent(db_session)
    payment_id = f"pay_test_{uuid.uuid4().hex}"
    data = _payment_payload(
        user_id=user_id,
        intent_id=intent_id,
        checkout_id=checkout_id,
        subscription_id=subscription_id,
        payment_id=payment_id,
        billing=billing,
        include_billing=include_billing,
    )
    raw_payload = json.dumps({
        "business_id": "biz_test",
        "type": "payment.succeeded",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data": data,
    }).encode()
    event_id = f"evt_geo_{uuid.uuid4().hex}"
    headers = _signed_headers(raw_payload, secret, webhook_id=event_id)

    result = await PaymentService().handle_webhook(db_session, raw_payload, headers)

    assert result == {"success": True}
    assert await _payment_country(db_session, payment_id) == expected


@pytest.mark.asyncio
async def test_duplicate_payment_fills_only_missing_billing_country(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DODO_TEST_PRODUCT_PRO_MONTHLY", "p_test_pro")
    user_id, intent_id, checkout_id, subscription_id = await _insert_test_intent(db_session)
    payment_id = f"pay_test_{uuid.uuid4().hex}"
    service = PaymentService()
    timestamp = {"timestamp": datetime.now(timezone.utc).isoformat()}
    base = _payment_payload(
        user_id=user_id,
        intent_id=intent_id,
        checkout_id=checkout_id,
        subscription_id=subscription_id,
        payment_id=payment_id,
        billing=None,
    )

    first = await service._handle_payment_succeeded(db_session, base, timestamp)
    assert first == {"success": True}
    assert await _payment_country(db_session, payment_id) is None

    filled_payload = {**base, "billing": {"country": "de"}}
    second = await service._handle_payment_succeeded(db_session, filled_payload, timestamp)
    assert second == {"success": True}
    assert await _payment_country(db_session, payment_id) == "DE"

    # An existing non-null country is never overwritten by a later event.
    overwrite = {**base, "billing": {"country": "US"}}
    third = await service._handle_payment_succeeded(db_session, overwrite, timestamp)
    assert third == {"success": True}
    assert await _payment_country(db_session, payment_id) == "DE"

    invalid = {**base, "billing": {"country": "USA"}}
    fourth = await service._handle_payment_succeeded(db_session, invalid, timestamp)
    assert fourth == {"success": True}
    assert await _payment_country(db_session, payment_id) == "DE"


@pytest.mark.asyncio
async def test_checkout_recovery_carries_billing_country_from_payment_response(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_test_billing(monkeypatch)
    user_id, intent_id, checkout_id, subscription_id = await _insert_pending_checkout(db_session)
    _stub_reconcile_lock(monkeypatch)
    state = _provider_state(user_id, intent_id, checkout_id, subscription_id)
    state["payment"]["billing"] = {
        "country": "gb",
        "card_issuing_country": "US",
        "city": "London",
    }
    provider = FakeProvider(state)

    result = await PaymentService(provider=provider).reconcile_checkout(  # type: ignore[arg-type]
        db_session, user_id
    )

    assert result["success"] is True
    payment_id = state["payment"]["payment_id"]
    assert await _payment_country(db_session, payment_id) == "GB"


@pytest.mark.asyncio
async def test_webhook_provider_replay_carries_billing_country(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_test_billing(monkeypatch)
    user_id, intent_id, checkout_id, subscription_id = await _insert_pending_checkout(db_session)
    state = _provider_state(user_id, intent_id, checkout_id, subscription_id)
    state["payment"]["billing"] = {"country": "fr", "card_issuing_country": "DE"}
    provider = FakeProvider(state)
    service = PaymentService(provider=provider)  # type: ignore[arg-type]

    result = await service.replay_provider_event(
        db_session,
        event_type="payment.succeeded",
        resource_id=state["payment"]["payment_id"],
    )

    assert result == {"success": True}
    assert await _payment_country(db_session, state["payment"]["payment_id"]) == "FR"
