"""Auth verification/reset delivery with a mocked Resend transport.

The test proves the end-to-end path the issue calls out: Better Auth support
mail is submitted through the real backend email service (only the HTTP
transport is mocked), recorded in the unified ledger, then reconciled by the
same signed provider events an operator would see in production. No request
leaves the machine.
"""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
import respx
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.database import models
from app.services.email_health_service import recipient_digest
from test.test_admin_support_actions_api import (
    _create_user,
    _credential_account,
    _headers,
)
from test.test_email_delivery_health import SECRET, _event_payload, _signed_headers

PREFIX = "test_auth_email_e2e_"


@pytest.fixture(autouse=True)
async def _clean_auth_email_rows(db_session: AsyncSession):
    async def clean() -> None:
        await db_session.execute(
            text(
                "DELETE FROM email_delivery_events WHERE provider_message_id LIKE :prefix"
            ),
            {"prefix": f"{PREFIX}%"},
        )
        await db_session.execute(
            text(
                "DELETE FROM email_outbound_messages WHERE provider_message_id LIKE :prefix "
                "OR idempotency_key LIKE :prefix"
            ),
            {"prefix": f"{PREFIX}%"},
        )
        await db_session.execute(
            text(
                "DELETE FROM email_recipient_suppressions WHERE source_event_id LIKE :prefix"
            ),
            {"prefix": f"{PREFIX}%"},
        )
        await db_session.execute(
            text("DELETE FROM admin_alerts WHERE dedupe_key LIKE 'email.%'")
        )
        await db_session.commit()

    await clean()
    yield
    await clean()


def _message_id() -> str:
    return f"{PREFIX}re_{uuid.uuid4().hex}"


@pytest.mark.asyncio
class TestAuthEmailDelivery:
    async def test_verification_and_reset_are_delivered_and_reconciled(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        monkeypatch.setattr(settings, "RESEND_WEBHOOK_SECRET", SECRET)
        monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
        monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
        monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test_key")
        monkeypatch.setattr(settings, "EMAIL_FROM", "noreply@latexy.xyz")
        monkeypatch.setattr(settings, "EMAIL_FROM_NAME", "Latexy")

        _, admin_headers = await _headers(db_session)
        verify_target, verify_email = await _create_user(
            db_session, email_verified=False
        )
        reset_target, reset_email = await _create_user(db_session)
        await _credential_account(db_session, reset_target, reset_email)

        verify_message_id = _message_id()
        reset_message_id = _message_id()

        with respx.mock(assert_all_called=True) as mock:
            route = mock.post("https://api.resend.com/emails").mock(
                side_effect=[
                    httpx.Response(200, json={"id": verify_message_id}),
                    httpx.Response(200, json={"id": reset_message_id}),
                ]
            )

            verification = await client.post(
                f"/admin/users/{verify_target}/support/resend-verification",
                json={"reason": "E2E verification delivery", "confirm": True},
                headers=admin_headers,
            )
            reset = await client.post(
                f"/admin/users/{reset_target}/support/password-reset",
                json={"reason": "E2E reset delivery", "confirm": True},
                headers=admin_headers,
            )

        assert verification.status_code == 200, verification.text
        assert reset.status_code == 200, reset.text
        assert route.call_count == 2
        sent_categories = {
            tag["value"]
            for call in route.calls
            for tag in json.loads(call.request.content)["tags"]
            if tag["name"] == "category"
        }
        assert sent_categories == {"auth_verification", "auth_password_reset"}
        assert verify_email not in verification.text
        assert reset_email not in reset.text

        rows = (
            await db_session.execute(
                select(models.EmailOutboundMessage).where(
                    models.EmailOutboundMessage.provider_message_id.in_(
                        [verify_message_id, reset_message_id]
                    )
                )
            )
        ).scalars().all()
        by_message = {row.provider_message_id: row for row in rows}
        assert by_message[verify_message_id].category == "auth_verification"
        assert by_message[reset_message_id].category == "auth_password_reset"
        assert all(row.source == "local" for row in rows)
        assert all(row.status == "accepted" for row in rows)

        for message_id in (verify_message_id, reset_message_id):
            payload = _event_payload("email.delivered", email_id=message_id)
            response = await client.post(
                "/webhooks/resend",
                content=payload,
                headers=_signed_headers(payload),
            )
            assert response.status_code == 200, response.text

        await db_session.refresh(by_message[verify_message_id])
        await db_session.refresh(by_message[reset_message_id])
        assert by_message[verify_message_id].status == "delivered"
        assert by_message[reset_message_id].status == "delivered"

        health = await client.get("/admin/email/health?days=30", headers=admin_headers)
        assert health.status_code == 200, health.text
        body = health.json()
        assert body["ledger"]["unmatched_provider_messages"] == 0
        assert body["ledger"]["match_rate_pct"] == 100.0
        assert body["ledger"]["outcomes"]["delivered"] >= 2

    async def test_suppressed_auth_target_is_not_sent(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
        monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
        monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test_key")
        monkeypatch.setattr(settings, "EMAIL_FROM", "noreply@latexy.xyz")
        monkeypatch.setattr(settings, "EMAIL_FROM_NAME", "Latexy")

        _, admin_headers = await _headers(db_session)
        target_id, email = await _create_user(db_session, email_verified=False)
        db_session.add(
            models.EmailRecipientSuppression(
                id=str(uuid.uuid4()),
                provider="resend",
                recipient_hash=recipient_digest(email),
                reason="complaint",
                source_event_id=f"{PREFIX}{uuid.uuid4().hex}",
            )
        )
        await db_session.commit()

        with respx.mock(assert_all_called=False) as mock:
            route = mock.post("https://api.resend.com/emails")
            response = await client.post(
                f"/admin/users/{target_id}/support/resend-verification",
                json={"reason": "Suppressed target", "confirm": True},
                headers=admin_headers,
            )

        assert response.status_code == 409
        assert "suppressed" in response.json()["detail"].lower()
        assert route.call_count == 0
