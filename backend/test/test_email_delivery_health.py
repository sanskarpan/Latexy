"""Resend delivery/bounce/complaint monitoring (F7 / #2117)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import models
from app.services.email_health_service import recipient_digest

PREFIX = "test_email_health_"
SECRET = "whsec_" + base64.b64encode(
    b"0123456789abcdef0123456789abcdef"
).decode("ascii")


def _message_id() -> str:
    return f"{PREFIX}re_{uuid.uuid4().hex}"


@pytest.fixture(autouse=True)
async def _clean_email_health_rows(db_session: AsyncSession):
    async def clean() -> None:
        await db_session.execute(
            text(
                "DELETE FROM email_recipient_suppressions "
                "WHERE source_event_id LIKE :prefix"
            ),
            {"prefix": f"{PREFIX}%"},
        )
        await db_session.execute(
            text("DELETE FROM email_delivery_events WHERE provider_event_id LIKE :prefix"),
            {"prefix": f"{PREFIX}%"},
        )
        await db_session.execute(
            text(
                "DELETE FROM email_outbound_messages WHERE idempotency_key LIKE :prefix "
                "OR provider_message_id LIKE :prefix"
            ),
            {"prefix": f"{PREFIX}%"},
        )
        await db_session.execute(
            text(
                "DELETE FROM email_outbound_messages WHERE provider_message_id IN "
                "(SELECT provider_message_id FROM document_email_deliveries "
                "WHERE provider_message_id IS NOT NULL AND user_id IN "
                "(SELECT id FROM users WHERE email LIKE :email))"
            ),
            {"email": f"{PREFIX}%"},
        )
        await db_session.execute(
            text(
                "DELETE FROM document_email_deliveries WHERE user_id IN "
                "(SELECT id FROM users WHERE email LIKE :email)"
            ),
            {"email": f"{PREFIX}%"},
        )
        await db_session.execute(
            text("DELETE FROM users WHERE email LIKE :email"),
            {"email": f"{PREFIX}%"},
        )
        await db_session.execute(
            text("DELETE FROM admin_alerts WHERE dedupe_key LIKE 'email.%'")
        )
        await db_session.commit()

    await clean()
    yield
    await clean()


async def _create_user(
    db: AsyncSession, *, role: str = "user", email: str | None = None
) -> str:
    user_id = str(uuid.uuid4())
    db.add(
        models.User(
            id=user_id,
            email=email or f"{PREFIX}{user_id.replace('-', '')}@example.com",
            name="Email Health User",
            role=role,
            email_verified=True,
            subscription_plan="free",
            subscription_status="inactive",
            trial_used=True,
            created_at=datetime.now(timezone.utc),
        )
    )
    await db.commit()
    return user_id


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_email_health_{uuid.uuid4().hex}"
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) '
            "VALUES (:id, :uid, :exp, :tok)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(timezone.utc).replace(year=2099),
            "tok": token,
        },
    )
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


async def _admin_headers(db: AsyncSession) -> dict[str, str]:
    admin_id = await _create_user(db, role="admin")
    return await _session_headers(db, admin_id)


async def _delivery_with_message_id(
    db: AsyncSession, *, provider_message_id: str, recipient: str = "owner@example.com"
) -> models.DocumentEmailDelivery:
    user_id = await _create_user(db)
    resume_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO resumes (id, user_id, title, latex_content) "
            "VALUES (:id, :user_id, 'Email Health Resume', '\\documentclass{article}')"
        ),
        {"id": resume_id, "user_id": user_id},
    )
    now = datetime.now(timezone.utc)
    delivery = models.DocumentEmailDelivery(
        id=str(uuid.uuid4()),
        user_id=user_id,
        resume_id=resume_id,
        recipient_email=recipient,
        idempotency_key=f"{PREFIX}delivery:{uuid.uuid4().hex}",
        provider="resend",
        status="accepted",
        provider_message_id=provider_message_id,
        attempts=1,
        next_attempt_at=now,
        accepted_at=now,
    )
    db.add(delivery)
    await db.commit()
    await db.refresh(delivery)
    return delivery


async def _ledger_row(
    db: AsyncSession,
    *,
    message_id: str,
    recipient: str = "owner@example.com",
    category: str = "auth_verification",
    key: str | None = None,
) -> models.EmailOutboundMessage:
    from app.services.email_ledger_service import record_send_attempt

    row = await record_send_attempt(
        db,
        category=category,
        recipient_email=recipient,
        accepted=True,
        provider_message_id=message_id,
        provider_status_code=200,
        idempotency_key=key or f"{PREFIX}key:{uuid.uuid4().hex}",
    )
    assert row is not None
    return row


def _event_payload(
    event_type: str,
    *,
    email_id: str | None = None,
    recipient: str = "owner@example.com",
    bounce: dict[str, Any] | None = None,
    origin: str | None = None,
    tags: list[dict[str, str]] | None = None,
) -> bytes:
    data: dict[str, Any] = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "subject": "Private subject that must not leak",
    }
    if email_id is not None:
        data["email_id"] = email_id
    if recipient:
        data["to"] = [recipient]
        data["email"] = recipient
    if bounce:
        data["bounce"] = bounce
    if tags:
        data["tags"] = tags
    if origin:
        data["origin"] = origin
        data["id"] = str(uuid.uuid4())
        data["source_id"] = email_id
    return json.dumps(
        {
            "type": event_type,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "data": data,
        }
    ).encode("utf-8")


def _signed_headers(
    payload: bytes,
    *,
    event_id: str | None = None,
    timestamp: int | None = None,
    secret: str = SECRET,
) -> dict[str, str]:
    webhook_id = event_id or f"{PREFIX}{uuid.uuid4().hex}"
    signed_at = str(timestamp if timestamp is not None else int(time.time()))
    key = secret.removeprefix("whsec_")
    signing_key = base64.b64decode(key + "=" * (-len(key) % 4))
    message = webhook_id.encode() + b"." + signed_at.encode() + b"." + payload
    signature = base64.b64encode(
        hmac.new(signing_key, message, hashlib.sha256).digest()
    ).decode()
    return {
        "svix-id": webhook_id,
        "svix-timestamp": signed_at,
        "svix-signature": f"v1,{signature}",
        "content-type": "application/json",
    }


async def _post_event(
    client: AsyncClient, payload: bytes, headers: dict[str, str]
) -> Any:
    return await client.post("/webhooks/resend", content=payload, headers=headers)


async def _event_count(db: AsyncSession) -> int:
    return int(
        (
            await db.execute(
                select(func.count(models.EmailDeliveryEvent.id)).where(
                    models.EmailDeliveryEvent.provider_event_id.like(f"{PREFIX}%")
                )
            )
        ).scalar_one()
    )


@pytest.mark.asyncio
class TestResendWebhook:
    async def test_rejects_invalid_signature_without_persisting(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        payload = _event_payload("email.delivered", email_id=str(uuid.uuid4()))
        headers = _signed_headers(payload)
        headers["svix-signature"] = "v1,not-a-valid-signature"

        response = await _post_event(client, payload, headers)

        assert response.status_code == 400
        assert await _event_count(db_session) == 0

    async def test_fails_closed_when_secret_is_not_configured(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(email_health_service.settings, "RESEND_WEBHOOK_SECRET", "")
        payload = _event_payload("email.delivered", email_id=str(uuid.uuid4()))
        headers = _signed_headers(payload)

        response = await _post_event(client, payload, headers)

        assert response.status_code == 503
        assert await _event_count(db_session) == 0

    async def test_delivered_event_maps_to_provider_message_id(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        message_id = _message_id()
        delivery = await _delivery_with_message_id(
            db_session, provider_message_id=message_id
        )
        payload = _event_payload("email.delivered", email_id=message_id)
        headers = _signed_headers(payload)

        response = await _post_event(client, payload, headers)

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "processed"
        event = (
            await db_session.execute(
                select(models.EmailDeliveryEvent).where(
                    models.EmailDeliveryEvent.provider_event_id == headers["svix-id"]
                )
            )
        ).scalar_one()
        assert event.event_type == "email.delivered"
        assert event.provider_message_id == message_id
        assert event.delivery_id == delivery.id
        assert event.recipient_hash == recipient_digest("owner@example.com")
        assert event.recipient_hash != "owner@example.com"
        assert not hasattr(event, "recipient_email")

    async def test_duplicate_webhook_id_is_idempotent(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        payload = _event_payload("email.delivered", email_id=_message_id())
        headers = _signed_headers(payload)

        first = await _post_event(client, payload, headers)
        second = await _post_event(client, payload, headers)

        assert first.status_code == 200
        assert first.json()["status"] == "processed"
        assert second.status_code == 200
        assert second.json()["status"] == "duplicate"
        assert await _event_count(db_session) == 1

    async def test_unknown_event_is_acknowledged_without_failure(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        payload = _event_payload("domain.created")
        headers = _signed_headers(payload)

        response = await _post_event(client, payload, headers)

        assert response.status_code == 200
        assert response.json()["status"] == "ignored"
        event = (
            await db_session.execute(
                select(models.EmailDeliveryEvent).where(
                    models.EmailDeliveryEvent.provider_event_id == headers["svix-id"]
                )
            )
        ).scalar_one()
        assert event.event_type == "unknown"

    async def test_old_timestamp_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        payload = _event_payload("email.delivered", email_id=_message_id())
        headers = _signed_headers(payload, timestamp=int(time.time()) - 3600)

        response = await _post_event(client, payload, headers)

        assert response.status_code == 400
        assert await _event_count(db_session) == 0

    async def test_complaint_suppresses_recipient_and_blocks_future_sends(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        payload = _event_payload(
            "email.complained",
            email_id=_message_id(),
            recipient="complained@example.com",
        )
        response = await _post_event(client, payload, _signed_headers(payload))

        assert response.status_code == 200
        assert await email_health_service.is_recipient_suppressed(
            db_session, "COMPLAINED@example.com"
        )
        assert not await email_health_service.is_recipient_suppressed(
            db_session, "clean@example.com"
        )
        suppression = (
            await db_session.execute(
                select(models.EmailRecipientSuppression).where(
                    models.EmailRecipientSuppression.recipient_hash
                    == recipient_digest("complained@example.com")
                )
            )
        ).scalar_one()
        assert suppression.reason == "complaint"
        assert suppression.recipient_hash != "complained@example.com"

    async def test_suppression_removed_clears_local_suppression(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        email = "removed@example.com"
        added = _event_payload("suppression.added", recipient=email, origin="manual")
        removed = _event_payload("suppression.removed", recipient=email)

        assert (
            await _post_event(client, added, _signed_headers(added))
        ).status_code == 200
        assert await email_health_service.is_recipient_suppressed(db_session, email)

        assert (
            await _post_event(client, removed, _signed_headers(removed))
        ).status_code == 200
        assert not await email_health_service.is_recipient_suppressed(db_session, email)


@pytest.mark.asyncio
class TestLedgerReconciliation:
    async def test_delivered_event_updates_ledger_status(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        message_id = _message_id()
        row = await _ledger_row(db_session, message_id=message_id)
        assert row.status == "accepted"

        payload = _event_payload("email.delivered", email_id=message_id)
        response = await _post_event(client, payload, _signed_headers(payload))

        assert response.status_code == 200
        await db_session.refresh(row)
        assert row.status == "delivered"
        assert row.provider_message_id == message_id
        assert row.accepted_at is not None
        assert row.delivered_at is not None
        assert row.last_event_at is not None

    async def test_delayed_then_delivered_does_not_downgrade(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        message_id = _message_id()
        row = await _ledger_row(db_session, message_id=message_id)
        for event_type in (
            "email.delivery_delayed",
            "email.delivered",
            "email.delivery_delayed",
        ):
            payload = _event_payload(event_type, email_id=message_id)
            response = await _post_event(client, payload, _signed_headers(payload))
            assert response.status_code == 200, response.text

        await db_session.refresh(row)
        assert row.status == "delivered"
        assert row.delayed_at is not None
        assert row.delivered_at is not None

    async def test_ledger_counts_match_signed_provider_outcomes(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        message_ids = [_message_id() for _ in range(5)]
        for message_id in message_ids:
            await _ledger_row(db_session, message_id=message_id)

        for message_id, event_type, bounce in (
            (message_ids[0], "email.delivered", None),
            (message_ids[1], "email.delivered", None),
            (message_ids[2], "email.delivered", None),
            (message_ids[3], "email.bounced", {"type": "Permanent"}),
            (message_ids[4], "email.complained", None),
        ):
            payload = _event_payload(
                event_type,
                email_id=message_id,
                recipient=f"parity-{message_id[-6:]}@example.com",
                bounce=bounce,
            )
            response = await _post_event(client, payload, _signed_headers(payload))
            assert response.status_code == 200, response.text

        headers = await _admin_headers(db_session)
        response = await client.get("/admin/email/health?days=30", headers=headers)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["summary"]["events"]["delivered"] == 3
        assert body["summary"]["events"]["bounced"] == 1
        assert body["summary"]["events"]["complained"] == 1
        assert body["ledger"]["outcomes"]["delivered"] == 3
        assert body["ledger"]["outcomes"]["bounced"] == 1
        assert body["ledger"]["outcomes"]["complained"] == 1
        assert body["ledger"]["provider_messages"] >= 5
        assert body["ledger"]["unmatched_provider_messages"] == 0
        assert body["ledger"]["match_rate_pct"] == 100.0
        assert body["ledger"]["parity_ok"] is True
        assert body["summary"]["outbound"]["total"] >= 5
        assert body["summary"]["rates_withheld"] is False

    async def test_unmatched_frontend_event_imports_provider_row(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        message_id = _message_id()
        recipient = "frontend-auth@example.com"
        payload = _event_payload(
            "email.delivered",
            email_id=message_id,
            recipient=recipient,
            tags=[
                {"name": "category", "value": "auth_verification"},
                {"name": "stream", "value": "transactional"},
            ],
        )
        response = await _post_event(client, payload, _signed_headers(payload))
        assert response.status_code == 200

        row = (
            await db_session.execute(
                select(models.EmailOutboundMessage).where(
                    models.EmailOutboundMessage.provider_message_id == message_id
                )
            )
        ).scalar_one()
        assert row.source == "provider"
        assert row.category == "auth_verification"
        assert row.stream == "transactional"
        assert row.status == "delivered"
        assert row.recipient_hash == recipient_digest(recipient)
        assert row.recipient_hash != recipient

    async def test_failed_event_is_idempotent(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        message_id = _message_id()
        row = await _ledger_row(db_session, message_id=message_id)
        payload = _event_payload("email.failed", email_id=message_id)
        headers = _signed_headers(payload)

        first = await _post_event(client, payload, headers)
        second = await _post_event(client, payload, headers)

        assert first.status_code == 200
        assert first.json()["status"] == "processed"
        assert second.status_code == 200
        assert second.json()["status"] == "duplicate"
        await db_session.refresh(row)
        assert row.status == "failed"
        assert row.failed_at is not None
        rows = (
            await db_session.execute(
                select(func.count(models.EmailOutboundMessage.id)).where(
                    models.EmailOutboundMessage.provider_message_id == message_id
                )
            )
        ).scalar_one()
        assert rows == 1

    async def test_rejected_attempt_is_idempotent_and_retry_can_succeed(
        self, db_session: AsyncSession
    ):
        from app.services.email_ledger_service import record_send_attempt

        key = f"{PREFIX}rejected:{uuid.uuid4().hex}"
        first = await record_send_attempt(
            db_session,
            category="auth_password_reset",
            recipient_email="owner@example.com",
            accepted=False,
            transient=False,
            provider_status_code=422,
            idempotency_key=key,
        )
        second = await record_send_attempt(
            db_session,
            category="auth_password_reset",
            recipient_email="owner@example.com",
            accepted=False,
            transient=False,
            provider_status_code=422,
            idempotency_key=key,
        )

        assert first is not None and second is not None
        assert first.id == second.id
        await db_session.refresh(first)
        assert first.status == "rejected"
        assert first.attempts == 2
        assert first.failure_code == "provider_rejected"
        assert first.provider_status_code == 422

        message_id = _message_id()
        recovered = await record_send_attempt(
            db_session,
            category="auth_password_reset",
            recipient_email="owner@example.com",
            accepted=True,
            provider_message_id=message_id,
            provider_status_code=200,
            idempotency_key=key,
        )
        assert recovered is not None
        await db_session.refresh(recovered)
        assert recovered.id == first.id
        assert recovered.status == "accepted"
        assert recovered.attempts == 3
        assert recovered.provider_message_id == message_id


@pytest.mark.asyncio
class TestLocalLedgerOutcomeLabels:
    """A local row must explain its own terminal provider outcome."""

    async def test_hard_bounce_sets_bounded_failure_code(self, db_session: AsyncSession):
        from datetime import datetime, timezone

        from app.services.email_ledger_service import reconcile_provider_event

        message_id = _message_id()
        row = await _ledger_row(db_session, message_id=message_id)
        await reconcile_provider_event(
            db_session,
            event_type="email.bounced",
            provider_message_id=message_id,
            recipient_hash=row.recipient_hash,
            bounce_type="permanent",
            occurred_at=datetime.now(timezone.utc),
        )
        await db_session.commit()
        await db_session.refresh(row)

        assert row.status == "bounced"
        assert row.failure_code == "bounce"
        assert row.retryable is False
        assert row.bounced_at is not None

    async def test_complaint_sets_bounded_failure_code(self, db_session: AsyncSession):
        from datetime import datetime, timezone

        from app.services.email_ledger_service import reconcile_provider_event

        message_id = _message_id()
        row = await _ledger_row(db_session, message_id=message_id)
        await reconcile_provider_event(
            db_session,
            event_type="email.complained",
            provider_message_id=message_id,
            recipient_hash=row.recipient_hash,
            bounce_type=None,
            occurred_at=datetime.now(timezone.utc),
        )
        await db_session.commit()
        await db_session.refresh(row)

        assert row.status == "complained"
        assert row.failure_code == "complaint"
        assert row.retryable is False

    async def test_late_delay_cannot_mark_a_delivered_row_retryable(
        self, db_session: AsyncSession
    ):
        from datetime import datetime, timezone

        from app.services.email_ledger_service import reconcile_provider_event

        message_id = _message_id()
        row = await _ledger_row(db_session, message_id=message_id)
        now = datetime.now(timezone.utc)
        await reconcile_provider_event(
            db_session,
            event_type="email.delivered",
            provider_message_id=message_id,
            recipient_hash=row.recipient_hash,
            bounce_type=None,
            occurred_at=now,
        )
        await db_session.commit()
        await db_session.refresh(row)
        assert row.status == "delivered"
        assert row.retryable is False

        await reconcile_provider_event(
            db_session,
            event_type="email.delivery_delayed",
            provider_message_id=message_id,
            recipient_hash=row.recipient_hash,
            bounce_type=None,
            occurred_at=now,
        )
        await db_session.commit()
        await db_session.refresh(row)

        assert row.status == "delivered"
        assert row.retryable is False

    async def test_transient_bounce_does_not_suppress_but_hard_bounce_does(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        soft_recipient = "soft-bounce@example.com"
        hard_recipient = "hard-bounce@example.com"

        soft = _event_payload(
            "email.bounced",
            email_id=_message_id(),
            recipient=soft_recipient,
            bounce={"type": "Temporary"},
        )
        assert (await _post_event(client, soft, _signed_headers(soft))).status_code == 200
        assert not await email_health_service.is_recipient_suppressed(
            db_session, soft_recipient
        )

        hard = _event_payload(
            "email.bounced",
            email_id=_message_id(),
            recipient=hard_recipient,
            bounce={"type": "Permanent"},
        )
        assert (await _post_event(client, hard, _signed_headers(hard))).status_code == 200
        assert await email_health_service.is_recipient_suppressed(
            db_session, hard_recipient
        )


@pytest.mark.asyncio
class TestTransactionalMarketingSeparation:
    """Marketing traffic is labelled, reported separately and alert-isolated."""

    async def _deliver(self, client: AsyncClient, *, stream: str, count: int):
        for index in range(count):
            payload = _event_payload(
                "email.delivered",
                email_id=_message_id(),
                recipient=f"{stream}-delivered-{index}@example.com",
                tags=[
                    {"name": "category", "value": "weekly_digest"},
                    {"name": "stream", "value": stream},
                ],
            )
            response = await _post_event(client, payload, _signed_headers(payload))
            assert response.status_code == 200, response.text

    async def test_health_reports_per_stream_ledger_outcomes(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        # Other suites share this database; assert the delta this test adds.
        before = await email_health_service.email_health(db_session, days=30)
        await self._deliver(client, stream="transactional", count=3)
        await self._deliver(client, stream="marketing", count=2)
        bounce_payload = _event_payload(
            "email.bounced",
            email_id=_message_id(),
            recipient="marketing-bounce@example.com",
            bounce={"type": "Permanent"},
            tags=[
                {"name": "category", "value": "weekly_digest"},
                {"name": "stream", "value": "marketing"},
            ],
        )
        assert (
            await _post_event(client, bounce_payload, _signed_headers(bounce_payload))
        ).status_code == 200

        headers = await _admin_headers(db_session)
        response = await client.get("/admin/email/health?days=30", headers=headers)

        assert response.status_code == 200, response.text
        streams = response.json()["streams"]
        base = before["streams"]
        assert (
            streams["transactional"]["outbound"]
            == base["transactional"]["outbound"] + 3
        )
        assert (
            streams["transactional"]["delivered"]
            == base["transactional"]["delivered"] + 3
        )
        assert (
            streams["transactional"]["bounced"]
            == base["transactional"]["bounced"]
        )
        assert streams["marketing"]["outbound"] == base["marketing"]["outbound"] + 3
        assert (
            streams["marketing"]["delivered"] == base["marketing"]["delivered"] + 2
        )
        assert streams["marketing"]["bounced"] == base["marketing"]["bounced"] + 1
        assert streams["unknown"]["outbound"] == base["unknown"]["outbound"]

    async def test_marketing_events_do_not_trigger_transactional_alerts(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        await self._deliver(client, stream="transactional", count=10)
        assert await email_health_service.email_alert_signals(db_session) == []

        # One marketing bounce and one marketing delay would push the overall
        # rates over both thresholds if marketing were mixed into the stream.
        for event_type, recipient, bounce in (
            ("email.bounced", "marketing-alert-bounce@example.com", {"type": "Permanent"}),
            ("email.delivery_delayed", "marketing-alert-delay@example.com", None),
        ):
            payload = _event_payload(
                event_type,
                email_id=_message_id(),
                recipient=recipient,
                bounce=bounce,
                tags=[
                    {"name": "category", "value": "weekly_digest"},
                    {"name": "stream", "value": "marketing"},
                ],
            )
            response = await _post_event(client, payload, _signed_headers(payload))
            assert response.status_code == 200, response.text

        assert await email_health_service.email_alert_signals(db_session) == []

        transactional_bounce = _event_payload(
            "email.bounced",
            email_id=_message_id(),
            recipient="transactional-alert-bounce@example.com",
            bounce={"type": "Permanent"},
            tags=[
                {"name": "category", "value": "auth_verification"},
                {"name": "stream", "value": "transactional"},
            ],
        )
        assert (
            await _post_event(
                client, transactional_bounce, _signed_headers(transactional_bounce)
            )
        ).status_code == 200

        signals = await email_health_service.email_alert_signals(db_session)
        by_key = {signal["dedupe_key"]: signal for signal in signals}
        bounce = by_key["email.bounce_rate"]["payload"]
        assert bounce["attempted"] == 11
        assert bounce["bounced"] == 1
        assert bounce["delayed"] == 0
        assert "email.delay_rate" not in by_key


@pytest.mark.asyncio
class TestEmailDeliveryAlerts:
    async def test_threshold_alert_signals_open_on_synthetic_events(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import admin_alert_service, email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        events = [
            ("email.delivered", None),
            ("email.delivered", None),
            ("email.delivered", None),
            ("email.delivered", None),
            ("email.delivered", None),
            ("email.bounced", {"type": "Permanent"}),
            ("email.complained", None),
            ("email.delivery_delayed", None),
        ]
        for index, (event_type, bounce) in enumerate(events):
            payload = _event_payload(
                event_type,
                email_id=_message_id(),
                recipient=f"alert-{index}@example.com",
                bounce=bounce,
            )
            response = await _post_event(client, payload, _signed_headers(payload))
            assert response.status_code == 200, response.text

        signals = await admin_alert_service.collect_signals(
            db_session, datetime.now(timezone.utc)
        )
        by_key = {signal["dedupe_key"]: signal for signal in signals}
        assert by_key["email.bounce_rate"]["severity"] == "high"
        assert by_key["email.complaint_rate"]["severity"] == "critical"
        assert by_key["email.delay_rate"]["severity"] == "high"
        assert by_key["email.bounce_rate"]["payload"]["attempted"] == 7
        assert by_key["email.bounce_rate"]["payload"]["rate_pct"] == pytest.approx(
            14.29
        )
        assert "example.com" not in str(by_key)

        result = await admin_alert_service.evaluate_alerts(
            db_session, now=datetime.now(timezone.utc)
        )
        assert result["opened"] >= 3
        keys = set(
            (
                await db_session.execute(
                    select(models.AdminAlert.dedupe_key).where(
                        models.AdminAlert.state == "open",
                        models.AdminAlert.dedupe_key.like("email.%"),
                    )
                )
            ).scalars()
        )
        assert {"email.bounce_rate", "email.complaint_rate", "email.delay_rate"} <= keys


@pytest.mark.asyncio
class TestEmailHealthAdminView:
    async def test_rates_recent_failures_and_suppression_status(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        for index in range(5):
            payload = _event_payload(
                "email.delivered",
                email_id=_message_id(),
                recipient=f"delivered-{index}@example.com",
            )
            assert (
                await _post_event(client, payload, _signed_headers(payload))
            ).status_code == 200
        for event_type, recipient in (
            ("email.bounced", "bounced@example.com"),
            ("email.complained", "complained@example.com"),
        ):
            bounce = (
                {"type": "Permanent", "subType": "General"}
                if event_type == "email.bounced"
                else None
            )
            payload = _event_payload(
                event_type,
                email_id=_message_id(),
                recipient=recipient,
                bounce=bounce,
            )
            assert (
                await _post_event(client, payload, _signed_headers(payload))
            ).status_code == 200
        delayed_payload = _event_payload(
            "email.delivery_delayed",
            email_id=_message_id(),
            recipient="delayed@example.com",
        )
        assert (
            await _post_event(
                client, delayed_payload, _signed_headers(delayed_payload)
            )
        ).status_code == 200

        headers = await _admin_headers(db_session)
        response = await client.get("/admin/email/health?days=30", headers=headers)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["summary"]["events"]["delivered"] == 5
        assert body["summary"]["events"]["bounced"] == 1
        assert body["summary"]["events"]["complained"] == 1
        assert body["summary"]["events"]["delayed"] == 1
        assert body["summary"]["events"]["delayed_messages"] == 1
        assert body["summary"]["attempted"] == 7
        assert body["summary"]["bounce_rate_pct"] == pytest.approx(14.29)
        assert body["summary"]["complaint_rate_pct"] == pytest.approx(14.29)
        assert body["summary"]["delay_rate_pct"] == pytest.approx(14.29)
        assert body["summary"]["rates_withheld"] is False
        assert body["suppression"]["status"] == "review"
        assert body["suppression"]["review_thresholds"]["delay_rate_pct"] == 1.0
        assert body["ledger"]["parity_ok"] is True
        assert body["suppression"]["active_recipients"] >= 2
        assert body["suppression"]["added_in_period"] >= 2
        assert body["recent_failures"]
        assert all(
            set(item)
            == {
                "event_type",
                "occurred_at",
                "bounce_type",
                "bounce_subtype",
                "retryable",
                "delivery_mapped",
                "delivery_status",
            }
            for item in body["recent_failures"]
        )

    async def test_rates_are_withheld_below_five_outcomes(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        payload = _event_payload("email.delivered", email_id=_message_id())
        assert (await _post_event(client, payload, _signed_headers(payload))).status_code == 200

        headers = await _admin_headers(db_session)
        response = await client.get("/admin/email/health?days=30", headers=headers)

        assert response.status_code == 200
        summary = response.json()["summary"]
        assert summary["attempted"] == 1
        assert summary["rates_withheld"] is True
        assert summary["bounce_rate_pct"] is None
        assert summary["complaint_rate_pct"] is None
        assert response.json()["minimum_rate_sample"] == 5

    async def test_endpoint_is_admin_only_and_contains_no_recipient_pii(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        from app.services import email_health_service

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        recipient = "private.recipient@example.com"
        payload = _event_payload(
            "email.bounced",
            email_id=_message_id(),
            recipient=recipient,
            bounce={"type": "Permanent", "subType": "MailboxFull"},
        )
        assert (await _post_event(client, payload, _signed_headers(payload))).status_code == 200

        non_admin = await _create_user(db_session)
        forbidden = await client.get(
            "/admin/email/health?days=30",
            headers=await _session_headers(db_session, non_admin),
        )
        assert forbidden.status_code == 403

        admin = await _admin_headers(db_session)
        response = await client.get("/admin/email/health?days=30", headers=admin)
        assert response.status_code == 200
        text_body = response.text.lower()
        assert recipient not in text_body
        assert "example.com" not in text_body
        assert "private subject" not in text_body
        assert "recipient_hash" not in text_body
        assert "provider_message_id" not in text_body
        assert "webhook-signature" not in text_body

    async def test_rejects_invalid_day_window(self, client: AsyncClient, db_session: AsyncSession):
        headers = await _admin_headers(db_session)
        response = await client.get("/admin/email/health?days=0", headers=headers)
        assert response.status_code == 422


class TestTransientRetryClassification:
    @pytest.mark.asyncio
    async def test_resend_message_id_is_returned_for_delivery_mapping(self):
        from unittest.mock import AsyncMock, MagicMock, patch

        from app.services.email_service import EmailService

        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"id": "re_provider_message"}
        with (
            patch("app.services.email_service.settings") as email_settings,
            patch("httpx.AsyncClient") as client_class,
        ):
            email_settings.EMAIL_ENABLED = True
            email_settings.EMAIL_PROVIDER = "resend"
            email_settings.RESEND_API_KEY = "re_test_key"
            email_settings.EMAIL_FROM = "noreply@latexy.io"
            email_settings.EMAIL_FROM_NAME = "Latexy"
            client = AsyncMock()
            client.post = AsyncMock(return_value=response)
            client_class.return_value.__aenter__ = AsyncMock(return_value=client)
            client_class.return_value.__aexit__ = AsyncMock(return_value=False)

            receipt = await EmailService().send_email_with_receipt(
                "owner@example.com", "Subject", "<p>Body</p>"
            )

        assert receipt.accepted is True
        assert receipt.transient is False
        assert receipt.provider_message_id == "re_provider_message"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status_code", "expected_transient"),
        [(503, True), (429, True), (422, False), (400, False)],
    )
    async def test_only_retryable_provider_statuses_are_transient(
        self, status_code: int, expected_transient: bool
    ):
        from unittest.mock import AsyncMock, MagicMock, patch

        from app.services.email_service import EmailService

        response = MagicMock()
        response.status_code = status_code
        response.json.return_value = {"id": "re_test"}
        with (
            patch("app.services.email_service.settings") as email_settings,
            patch("httpx.AsyncClient") as client_class,
        ):
            email_settings.EMAIL_ENABLED = True
            email_settings.EMAIL_PROVIDER = "resend"
            email_settings.RESEND_API_KEY = "re_test_key"
            email_settings.EMAIL_FROM = "noreply@latexy.io"
            email_settings.EMAIL_FROM_NAME = "Latexy"
            client = AsyncMock()
            client.post = AsyncMock(return_value=response)
            client_class.return_value.__aenter__ = AsyncMock(return_value=client)
            client_class.return_value.__aexit__ = AsyncMock(return_value=False)

            receipt = await EmailService().send_email_with_receipt(
                "owner@example.com", "Subject", "<p>Body</p>"
            )

        assert receipt.accepted is (status_code in {200, 201})
        assert receipt.transient is expected_transient
        assert receipt.status_code == status_code


@pytest.mark.asyncio
class TestDocumentDeliveryRetryPolicy:
    async def test_permanent_provider_rejection_exhausts_retries(
        self, client: AsyncClient, auth_headers: dict, db_session: AsyncSession
    ):
        from unittest.mock import AsyncMock, patch

        from app.services.email_service import EmailSendResult
        from test.test_document_delivery import _resume_with_compilation, _user_id

        user_id = await _user_id(db_session, auth_headers)
        resume_id = await _resume_with_compilation(db_session, user_id)
        receipt = EmailSendResult(accepted=False, transient=False, status_code=422)
        with (
            patch("app.services.storage_service.download_bytes", return_value=b"%PDF-1.7"),
            patch(
                "app.api.document_delivery_routes.email_service.send_email_with_receipt",
                new=AsyncMock(return_value=receipt),
            ),
        ):
            response = await client.post(
                f"/export/{resume_id}/email", headers=auth_headers, json={}
            )

        assert response.status_code == 503
        delivery = (
            await db_session.execute(
                select(models.DocumentEmailDelivery).where(
                    models.DocumentEmailDelivery.resume_id == resume_id
                )
            )
        ).scalar_one()
        assert delivery.status == "failed"
        assert delivery.attempts >= 1
        assert delivery.last_error == "provider_rejected"

    async def test_suppressed_recipient_blocks_document_delivery(
        self, client: AsyncClient, auth_headers: dict, db_session: AsyncSession, monkeypatch
    ):
        from unittest.mock import patch

        from app.services import email_health_service
        from test.test_document_delivery import _resume_with_compilation, _user_id

        monkeypatch.setattr(
            email_health_service.settings, "RESEND_WEBHOOK_SECRET", SECRET
        )
        user_id = await _user_id(db_session, auth_headers)
        resume_id = await _resume_with_compilation(db_session, user_id)
        email = str(
            (
                await db_session.execute(
                    text("SELECT email FROM users WHERE id = :uid"), {"uid": user_id}
                )
            ).scalar_one()
        )
        payload = _event_payload(
            "email.complained", email_id=_message_id(), recipient=email
        )
        assert (await _post_event(client, payload, _signed_headers(payload))).status_code == 200

        with patch("app.services.storage_service.download_bytes") as download:
            response = await client.post(
                f"/export/{resume_id}/email", headers=auth_headers, json={}
            )

        assert response.status_code == 422
        assert "cannot receive document emails" in response.json()["detail"]
        download.assert_not_called()

    async def test_transient_provider_failure_remains_retryable(
        self, client: AsyncClient, auth_headers: dict, db_session: AsyncSession
    ):
        from unittest.mock import AsyncMock, patch

        from app.services.email_service import EmailSendResult
        from test.test_document_delivery import _resume_with_compilation, _user_id

        user_id = await _user_id(db_session, auth_headers)
        resume_id = await _resume_with_compilation(db_session, user_id)
        receipt = EmailSendResult(accepted=False, transient=True, status_code=503)
        with (
            patch("app.services.storage_service.download_bytes", return_value=b"%PDF-1.7"),
            patch(
                "app.api.document_delivery_routes.email_service.send_email_with_receipt",
                new=AsyncMock(return_value=receipt),
            ),
        ):
            response = await client.post(
                f"/export/{resume_id}/email", headers=auth_headers, json={}
            )

        assert response.status_code == 503
        delivery = (
            await db_session.execute(
                select(models.DocumentEmailDelivery).where(
                    models.DocumentEmailDelivery.resume_id == resume_id
                )
            )
        ).scalar_one()
        assert delivery.status == "pending"
        assert delivery.last_error == "provider_transient"


class TestMigration:
    def test_revision_is_chained_after_trial_attribution(self) -> None:
        path = (
            Path(__file__).parents[1]
            / "alembic/versions/0087_email_delivery_events.py"
        )
        spec = importlib.util.spec_from_file_location("email_delivery_events_migration", path)
        migration = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(migration)

        assert migration.revision == "0087_email_delivery_events"
        assert migration.down_revision == "0086_trial_attribution"
        source = path.read_text()
        assert "email_delivery_events" in source
        assert "email_recipient_suppressions" in source
        assert "drop_table" in source

    def test_outbound_ledger_migration_is_reversible_and_chained(self) -> None:
        path = (
            Path(__file__).parents[1]
            / "alembic/versions/0111_email_outbound_ledger.py"
        )
        spec = importlib.util.spec_from_file_location(
            "email_outbound_ledger_migration", path
        )
        migration = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(migration)

        assert migration.revision == "0111_email_outbound_ledger"
        assert migration.down_revision == "0109_error_alerts"
        source = path.read_text()
        assert "email_outbound_messages" in source
        assert "uq_email_outbound_messages_provider_message" in source
        assert "uq_email_outbound_messages_provider_idempotency" in source
        assert "drop_table" in source
