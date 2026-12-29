"""Localization usage and error coverage analytics (issue #2150).

Covers the bounded localization event payload boundary, consent gating and
withdrawal, idempotent retries, invalid input rejection, first-party page-view
and feature-usage locale tagging, aggregate reporting by UI locale, locale
switch rate, missing-key/English-fallback coverage gaps, period filtering,
small-cohort suppression, internal/test cohort exclusion, privacy and
admin-only access.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import UsageAnalytics

NOW = datetime.now(timezone.utc)
EVENTS = "/analytics/i18n/events"
REPORT = "/admin/analytics/localization"
PAGE_VIEW = "/analytics/track/page-view"
FEATURE_USAGE = "/analytics/track/feature-usage"
RANGE = {"start_date": "2019-05-01", "end_date": "2019-05-07"}
DAY = datetime(2019, 5, 3, 12, tzinfo=timezone.utc)


def _id(prefix: str = "test-localization") -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


class LocalizationSeed:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.user_ids: list[str] = []
        self.anonymous_ids: set[str] = set()

    async def user(
        self,
        *,
        role: str = "user",
        plan: str = "free",
        is_test_account: bool = False,
        created_at: datetime | None = None,
    ) -> str:
        user_id = str(uuid.uuid4())
        await self.db.execute(
            text(
                "INSERT INTO users (id, email, name, role, email_verified, "
                "subscription_plan, subscription_status, auth_provider, trial_used, "
                "is_test_account, created_at) "
                "VALUES (:id, :email, 'Localization User', :role, true, :plan, "
                "'active', 'email', false, :is_test, :created)"
            ),
            {
                "id": user_id,
                "email": f"test_localization_{user_id.replace('-', '')}@example.com",
                "role": role,
                "plan": plan,
                "is_test": is_test_account,
                "created": created_at or NOW,
            },
        )
        self.user_ids.append(user_id)
        return user_id

    async def session_headers(self, user_id: str) -> dict[str, str]:
        token = f"test_sess_localization_{uuid.uuid4().hex}"
        await self.db.execute(
            text(
                'INSERT INTO session (id, "userId", "expiresAt", token) '
                "VALUES (:id, :uid, :exp, :tok)"
            ),
            {
                "id": str(uuid.uuid4()),
                "uid": user_id,
                "exp": NOW + timedelta(days=1),
                "tok": token,
            },
        )
        await self.db.commit()
        return {"Authorization": f"Bearer {token}"}

    async def admin_headers(self) -> dict[str, str]:
        return await self.session_headers(await self.user(role="admin", plan="pro"))

    async def consent(
        self,
        anonymous_id: str | None = None,
        *,
        decision: str = "granted",
        created_at: datetime | None = None,
    ) -> str:
        identifier = anonymous_id or _id("test-localization-anon")
        self.anonymous_ids.add(identifier)
        action = {
            "granted": "consent_granted",
            "denied": "consent_denied",
            "withdrawn": "consent_withdrawn",
        }[decision]
        await self.db.execute(
            text(
                "INSERT INTO usage_analytics "
                "(id, user_id, device_fingerprint, action, resource_type, "
                "event_metadata, created_at) "
                "VALUES (:id, NULL, NULL, :action, 'consent', "
                "CAST(:metadata AS JSONB), :created)"
            ),
            {
                "id": str(uuid.uuid4()),
                "action": action,
                "metadata": json.dumps(
                    {
                        "decision": decision,
                        "surface": "banner",
                        "source": "first_party_consent",
                        "anonymous_id": identifier,
                        "event_id": _id("test-localization-consent"),
                    }
                ),
                "created": created_at or NOW,
            },
        )
        await self.db.commit()
        return identifier

    async def usage(
        self,
        action: str,
        locale: str | None,
        *,
        user_id: str | None = None,
        device_fingerprint: str | None = None,
        created_at: datetime | None = None,
        metadata_extra: dict[str, object] | None = None,
        is_test_event: bool = False,
        ip_address: str | None = None,
        user_agent: str | None = None,
        identityless: bool = False,
    ) -> None:
        metadata: dict[str, object] = {}
        if locale is not None:
            metadata["ui_locale"] = locale
        if metadata_extra:
            metadata.update(metadata_extra)
        fingerprint = device_fingerprint
        if identityless:
            user_id = None
            fingerprint = None
            metadata["test_marker"] = _id("test-localization-row")
        elif user_id is None and fingerprint is None:
            fingerprint = _id("test-localization-device")
        row = UsageAnalytics(
            user_id=user_id,
            device_fingerprint=fingerprint,
            action=action,
            resource_type=(
                "localization"
                if action in {"locale_switch", "missing_key", "fallback_en"}
                else "page_view"
                if action == "page_view"
                else "feature"
            ),
            event_metadata=metadata,
            ip_address=ip_address,
            user_agent=user_agent,
            is_test_event=is_test_event,
            created_at=created_at or DAY,
        )
        self.db.add(row)
        await self.db.commit()

    async def locale_event(
        self,
        action: str,
        locale: str,
        *,
        message_key: str | None = None,
        reason: str | None = None,
        from_locale: str | None = None,
        created_at: datetime | None = None,
        event_id: str | None = None,
        is_test_event: bool = False,
    ) -> str:
        identifier = event_id or _id("test-localization-event")
        metadata: dict[str, object] = {
            "ui_locale": locale,
            "reason": reason
            or {
                "locale_switch": "user_selected",
                "missing_key": "unknown_key",
                "fallback_en": "missing_override",
            }[action],
            "source": "first_party_localization",
            "event_id": identifier,
        }
        if message_key is not None:
            metadata["message_key"] = message_key
        if from_locale is not None:
            metadata["from_locale"] = from_locale
        self.db.add(
            UsageAnalytics(
                user_id=None,
                device_fingerprint=None,
                action=action,
                resource_type="localization",
                event_metadata=metadata,
                ip_address=None,
                user_agent=None,
                is_test_event=is_test_event,
                created_at=created_at or DAY,
            )
        )
        await self.db.commit()
        return identifier

    async def cleanup(self) -> None:
        if self.user_ids:
            await self.db.execute(
                text(
                    "DELETE FROM usage_analytics "
                    "WHERE user_id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"ids": self.user_ids},
            )
            await self.db.execute(
                text('DELETE FROM session WHERE "userId" = ANY(:ids)'),
                {"ids": self.user_ids},
            )
            await self.db.execute(
                text("DELETE FROM users WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": self.user_ids},
            )
        await self.db.execute(
            text(
                "DELETE FROM usage_analytics "
                "WHERE event_metadata->>'event_id' LIKE 'test-localization-%' "
                "OR event_metadata->>'test_marker' LIKE 'test-localization-%' "
                "OR device_fingerprint LIKE 'test-localization-%' "
                "OR (action IN ('consent_granted', 'consent_denied', "
                "'consent_withdrawn') AND event_metadata->>'anonymous_id' = ANY(:ids))"
            ),
            {"ids": list(self.anonymous_ids)},
        )
        await self.db.commit()


@pytest.fixture
async def localization_seed(db_session: AsyncSession):
    seed = LocalizationSeed(db_session)
    yield seed
    await seed.cleanup()


async def _report(
    client: AsyncClient,
    headers: dict[str, str],
    params: dict[str, object] | None = None,
) -> dict:
    response = await client.get(REPORT, params=params or RANGE, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _payload(
    *,
    action: str = "missing_key",
    ui_locale: str = "hi",
    anonymous_id: str,
    event_id: str | None = None,
    message_key: str | None = "workspace.noSearchResults",
    reason: str = "unknown_key",
    from_locale: str | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "action": action,
        "ui_locale": ui_locale,
        "reason": reason,
        "anonymous_id": anonymous_id,
        "event_id": event_id or _id("test-localization-event"),
    }
    if message_key is not None:
        payload["message_key"] = message_key
    if from_locale is not None:
        payload["from_locale"] = from_locale
    return payload


class TestLocalizationVocabularyStatic:
    def test_bounded_vocabulary_rejects_free_text(self) -> None:
        from app.services.localization_analytics_service import (
            ALLOWED_MESSAGE_KEYS,
            MESSAGE_KEYS,
            UI_LOCALES,
            normalize_message_key,
            normalize_ui_locale,
        )

        assert UI_LOCALES == ("en", "hi", "mr", "te", "pa", "bn")
        assert "workspace.noSearchResults" in MESSAGE_KEYS
        assert "unknown" in ALLOWED_MESSAGE_KEYS
        assert normalize_ui_locale("hi") == "hi"
        assert normalize_ui_locale("fr") is None
        assert normalize_ui_locale("person@example.com") is None
        assert normalize_message_key("nav.dashboard") == "nav.dashboard"
        assert normalize_message_key("unknown") == "unknown"
        for bad in ("person@example.com", "free form text", "nav.notReal"):
            with pytest.raises(ValueError):
                normalize_message_key(bad)


class TestLocalizationCapture:
    async def test_records_consent_gated_event_without_pii(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        anonymous_id = await localization_seed.consent()
        event_id = _id("test-localization-event")
        payload = {
            "action": "missing_key",
            "ui_locale": "hi",
            "message_key": "workspace.noSearchResults",
            "reason": "missing_override",
            "event_id": event_id,
            "anonymous_id": anonymous_id,
        }

        response = await client.post(EVENTS, json=payload)
        assert response.status_code == 202, response.text
        body = response.json()
        assert body["accepted"] is True
        assert body["recorded"] is True
        assert body["duplicate"] is False
        assert body["action"] == "missing_key"
        assert body["ui_locale"] == "hi"

        row = (
            await db_session.execute(
                text(
                    "SELECT action, resource_type, user_id, device_fingerprint, "
                    "ip_address, user_agent, event_metadata, is_test_event "
                    "FROM usage_analytics "
                    "WHERE event_metadata->>'event_id' = :event_id"
                ),
                {"event_id": event_id},
            )
        ).one()
        assert row.action == "missing_key"
        assert row.resource_type == "localization"
        assert row.user_id is None
        assert row.device_fingerprint is None
        assert row.ip_address is None
        assert row.user_agent is None
        assert row.is_test_event is False
        assert row.event_metadata == {
            "ui_locale": "hi",
            "reason": "missing_override",
            "message_key": "workspace.noSearchResults",
            "event_id": event_id,
        }
        serialized = json.dumps(row.event_metadata).lower()
        for forbidden in (
            anonymous_id.lower(),
            "email",
            "name",
            "document",
            "latex",
            "resume",
            "person@example.com",
            "ip_address",
            "user_agent",
        ):
            assert forbidden not in serialized

    async def test_locale_switch_records_from_and_to_enum(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        anonymous_id = await localization_seed.consent()
        event_id = _id("test-localization-event")
        payload = _payload(
            action="locale_switch",
            ui_locale="mr",
            from_locale="en",
            reason="user_selected",
            message_key=None,
            event_id=event_id,
            anonymous_id=anonymous_id,
        )
        response = await client.post(EVENTS, json=payload)
        assert response.status_code == 202, response.text

        metadata = (
            await db_session.execute(
                text(
                    "SELECT event_metadata FROM usage_analytics "
                    "WHERE event_metadata->>'event_id' = :event_id"
                ),
                {"event_id": event_id},
            )
        ).scalar_one()
        assert metadata == {
            "ui_locale": "mr",
            "from_locale": "en",
            "reason": "user_selected",
            "event_id": event_id,
        }

    async def test_consent_is_required_and_withdrawal_supersedes_grant(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        no_consent = _payload(anonymous_id=_id("test-localization-anon"))
        localization_seed.anonymous_ids.add(str(no_consent["anonymous_id"]))
        response = await client.post(EVENTS, json=no_consent)
        assert response.status_code == 403, response.text

        denied_id = await localization_seed.consent(decision="denied")
        denied = _payload(anonymous_id=denied_id)
        response = await client.post(EVENTS, json=denied)
        assert response.status_code == 403, response.text

        withdrawn_id = await localization_seed.consent()
        await localization_seed.consent(
            withdrawn_id,
            decision="withdrawn",
            created_at=NOW + timedelta(minutes=1),
        )
        withdrawn = _payload(anonymous_id=withdrawn_id)
        response = await client.post(EVENTS, json=withdrawn)
        assert response.status_code == 403, response.text

        await localization_seed.consent(
            withdrawn_id,
            decision="granted",
            created_at=NOW + timedelta(minutes=2),
        )
        allowed = _payload(anonymous_id=withdrawn_id)
        response = await client.post(EVENTS, json=allowed)
        assert response.status_code == 202, response.text
        assert response.json()["recorded"] is True

        rejected = (
            await db_session.execute(
                text(
                    "SELECT count(*) FROM usage_analytics "
                    "WHERE event_metadata->>'event_id' = ANY(:ids)"
                ),
                {
                    "ids": [
                        no_consent["event_id"],
                        denied["event_id"],
                        withdrawn["event_id"],
                    ]
                },
            )
        ).scalar_one()
        assert rejected == 0

    async def test_rejects_unknown_fields_and_invalid_enums(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        anonymous_id = await localization_seed.consent()

        with_email = _payload(anonymous_id=anonymous_id)
        with_email["email"] = "person@example.com"
        response = await client.post(EVENTS, json=with_email)
        assert response.status_code == 422, response.text

        invalid_payloads = [
            _payload(anonymous_id=anonymous_id, action="locale_changed"),
            _payload(anonymous_id=anonymous_id, ui_locale="fr"),
            _payload(anonymous_id=anonymous_id, ui_locale="HI"),
            _payload(
                anonymous_id=anonymous_id,
                action="locale_switch",
                message_key=None,
                from_locale="fr",
                reason="user_selected",
            ),
            _payload(anonymous_id=anonymous_id, message_key="person@example.com"),
            _payload(anonymous_id=anonymous_id, message_key="free form text"),
            _payload(anonymous_id=anonymous_id, message_key="nav.unknownKey"),
            _payload(anonymous_id=anonymous_id, reason="free text"),
            _payload(anonymous_id="has spaces"),
            _payload(anonymous_id=anonymous_id, event_id="has spaces"),
        ]
        for payload in invalid_payloads:
            response = await client.post(EVENTS, json=payload)
            assert response.status_code == 422, (payload, response.text)

        stored = (
            await db_session.execute(
                text(
                    "SELECT count(*) FROM usage_analytics "
                    "WHERE event_metadata->>'event_id' = ANY(:ids)"
                ),
                {
                    "ids": [
                        payload.get("event_id")
                        for payload in invalid_payloads
                        if payload.get("event_id")
                    ]
                },
            )
        ).scalar_one()
        assert stored == 0

    async def test_duplicate_event_id_is_idempotent(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        anonymous_id = await localization_seed.consent()
        payload = _payload(
            action="fallback_en",
            ui_locale="bn",
            message_key="nav.dashboard",
            reason="missing_override",
            anonymous_id=anonymous_id,
        )

        first = await client.post(EVENTS, json=payload)
        second = await client.post(EVENTS, json=payload)
        assert first.status_code == 202, first.text
        assert second.status_code == 202, second.text
        assert first.json()["recorded"] is True
        assert second.json()["recorded"] is False
        assert second.json()["duplicate"] is True

        count = (
            await db_session.execute(
                text(
                    "SELECT count(*) FROM usage_analytics "
                    "WHERE event_metadata->>'event_id' = :event_id"
                ),
                {"event_id": payload["event_id"]},
            )
        ).scalar_one()
        assert count == 1

    async def test_page_view_and_feature_usage_routes_store_locale_enum(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        page_device = _id("test-localization-device")
        response = await client.post(
            PAGE_VIEW,
            params={
                "page": "landing",
                "device_fingerprint": page_device,
                "ui_locale": "hi",
            },
        )
        assert response.status_code == 201, response.text

        feature_device = _id("test-localization-device")
        response = await client.post(
            FEATURE_USAGE,
            params={
                "feature": "optimize",
                "device_fingerprint": feature_device,
                "ui_locale": "mr",
            },
        )
        assert response.status_code == 201, response.text

        invalid = await client.post(
            PAGE_VIEW,
            params={
                "page": "landing",
                "device_fingerprint": _id("test-localization-device"),
                "ui_locale": "fr",
            },
        )
        assert invalid.status_code == 422, invalid.text
        invalid_feature = await client.post(
            FEATURE_USAGE,
            params={
                "feature": "optimize",
                "device_fingerprint": _id("test-localization-device"),
                "ui_locale": "fr",
            },
        )
        assert invalid_feature.status_code == 422, invalid_feature.text

        rows = (
            await db_session.execute(
                text(
                    "SELECT action, event_metadata FROM usage_analytics "
                    "WHERE device_fingerprint = ANY(:devices) "
                    "ORDER BY action"
                ),
                {"devices": [page_device, feature_device]},
            )
        ).all()
        by_action = {row.action: row.event_metadata for row in rows}
        assert by_action["page_view"]["ui_locale"] == "hi"
        assert by_action["feature_usage"]["ui_locale"] == "mr"

    async def test_internal_account_capture_sets_test_flag_without_storing_user_id(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        internal_user = await localization_seed.user(is_test_account=True)
        headers = await localization_seed.session_headers(internal_user)
        anonymous_id = await localization_seed.consent()
        event_ids: list[str] = []
        for _ in range(5):
            event_id = _id("test-localization-event")
            event_ids.append(event_id)
            response = await client.post(
                EVENTS,
                json=_payload(
                    action="missing_key",
                    ui_locale="pa",
                    message_key="nav.workspace",
                    reason="unknown_key",
                    anonymous_id=anonymous_id,
                    event_id=event_id,
                ),
                headers=headers,
            )
            assert response.status_code == 202, response.text

        rows = (
            await db_session.execute(
                text(
                    "SELECT user_id, device_fingerprint, is_test_event "
                    "FROM usage_analytics "
                    "WHERE event_metadata->>'event_id' = ANY(:ids)"
                ),
                {"ids": event_ids},
            )
        ).all()
        assert len(rows) == 5
        assert all(row.user_id is None for row in rows)
        assert all(row.device_fingerprint is None for row in rows)
        assert all(row.is_test_event is True for row in rows)

        admin_headers = await localization_seed.admin_headers()
        today = datetime.now(timezone.utc).date()
        current_range = {
            "start_date": (today - timedelta(days=6)).isoformat(),
            "end_date": today.isoformat(),
        }
        default = await _report(client, admin_headers, current_range)
        pa = next(row for row in default["by_locale"] if row["locale"] == "pa")
        assert pa["missing_keys"] == 0
        assert not [
            row for row in default["message_errors"] if row["locale"] == "pa"
        ]

        included = await _report(
            client,
            admin_headers,
            {**current_range, "include_internal": "true"},
        )
        pa_included = next(
            row for row in included["by_locale"] if row["locale"] == "pa"
        )
        assert pa_included["missing_keys"] == 5

    async def test_regular_signed_in_capture_is_not_flagged_internal_and_keeps_no_user_id(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        user_id = await localization_seed.user(is_test_account=False)
        headers = await localization_seed.session_headers(user_id)
        anonymous_id = await localization_seed.consent()
        event_id = _id("test-localization-event")
        response = await client.post(
            EVENTS,
            json=_payload(anonymous_id=anonymous_id, event_id=event_id),
            headers=headers,
        )
        assert response.status_code == 202, response.text
        row = (
            await db_session.execute(
                text(
                    "SELECT user_id, device_fingerprint, is_test_event "
                    "FROM usage_analytics "
                    "WHERE event_metadata->>'event_id' = :event_id"
                ),
                {"event_id": event_id},
            )
        ).one()
        assert row.user_id is None
        assert row.device_fingerprint is None
        assert row.is_test_event is False


class TestLocalizationReport:
    async def test_aggregates_active_locales_switch_rate_and_errors(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        hi_users = [await localization_seed.user() for _ in range(5)]
        for user_id in hi_users:
            await localization_seed.usage("page_view", "hi", user_id=user_id)
            await localization_seed.usage("feature_usage", "hi", user_id=user_id)
            # A non-enum locale on an otherwise valid event must be ignored.
            await localization_seed.usage("page_view", "fr", user_id=user_id)

        en_users = [await localization_seed.user() for _ in range(5)]
        for user_id in en_users:
            await localization_seed.usage("page_view", "en", user_id=user_id)

        for _ in range(5):
            await localization_seed.locale_event(
                "locale_switch",
                "hi",
                from_locale="en",
                reason="user_selected",
            )
            await localization_seed.locale_event(
                "missing_key",
                "hi",
                message_key="workspace.noSearchResults",
                reason="unknown_key",
            )
            await localization_seed.locale_event(
                "fallback_en",
                "hi",
                message_key="nav.dashboard",
                reason="missing_override",
            )

        body = await _report(client, await localization_seed.admin_headers())

        assert body["minimum_cohort_size"] == 5
        assert body["supported_locales"] == ["en", "hi", "mr", "te", "pa", "bn"]
        by_locale = {row["locale"]: row for row in body["by_locale"]}
        assert "fr" not in by_locale
        assert by_locale["hi"]["active_users"] == 5
        assert by_locale["hi"]["page_views"] == 5
        assert by_locale["hi"]["feature_events"] == 5
        assert by_locale["hi"]["locale_switches"] == 5
        assert by_locale["hi"]["missing_keys"] == 5
        assert by_locale["hi"]["fallback_en"] == 5
        assert by_locale["hi"]["switches_per_100_active_users"] == 100.0
        assert by_locale["hi"]["suppressed"] is False
        assert by_locale["en"]["active_users"] == 5
        assert by_locale["en"]["page_views"] == 5

        switch_rates = {row["locale"]: row for row in body["locale_switch_rate"]}
        assert switch_rates["hi"]["switches_per_100_active_users"] == 100.0
        assert switch_rates["hi"]["active_users"] == 5
        assert switch_rates["hi"]["locale_switches"] == 5

        gaps = {
            (row["locale"], row["message_key"]): row for row in body["coverage_gaps"]
        }
        assert gaps[("hi", "workspace.noSearchResults")]["missing_key"] == 5
        assert gaps[("hi", "workspace.noSearchResults")]["fallback_en"] == 0
        assert gaps[("hi", "workspace.noSearchResults")]["total"] == 5
        assert gaps[("hi", "nav.dashboard")]["fallback_en"] == 5
        assert gaps[("hi", "nav.dashboard")]["missing_key"] == 0

        message_errors = {
            (row["locale"], row["message_key"], row["reason"]): row
            for row in body["message_errors"]
        }
        assert message_errors[
            ("hi", "workspace.noSearchResults", "unknown_key")
        ]["missing_key"] == 5
        assert message_errors[
            ("hi", "nav.dashboard", "missing_override")
        ]["fallback_en"] == 5

        assert body["summary"]["locale_switches"] == 5
        assert body["summary"]["missing_keys"] == 5
        assert body["summary"]["fallback_en"] == 5

        serialized = json.dumps(body).lower()
        for forbidden in (
            *hi_users[:1],
            *en_users[:1],
            "user_id",
            "anonymous_id",
            "event_id",
            "event_metadata",
            "device_fingerprint",
            "@example.com",
            "localization user",
            "ip_address",
            "user_agent",
            "translated text:",
        ):
            assert forbidden.lower() not in serialized

    async def test_small_cohorts_and_errors_are_suppressed(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        users = [await localization_seed.user() for _ in range(4)]
        for user_id in users:
            await localization_seed.usage("page_view", "hi", user_id=user_id)
            await localization_seed.usage("feature_usage", "hi", user_id=user_id)
        for _ in range(4):
            await localization_seed.locale_event(
                "fallback_en",
                "hi",
                message_key="nav.dashboard",
            )

        body = await _report(client, await localization_seed.admin_headers())
        hi = next(row for row in body["by_locale"] if row["locale"] == "hi")
        assert hi["suppressed"] is True
        assert hi["active_users"] is None
        assert hi["page_views"] is None
        assert hi["feature_events"] is None
        assert hi["fallback_en"] is None
        assert hi["switches_per_100_active_users"] is None
        assert "active_users" in hi["suppressed_cells"]
        assert "fallback_en" in hi["suppressed_cells"]

        # A hidden locale cohort also drops its error breakdown rows and
        # suppresses its switch breakdown instead of exposing counts there.
        assert not [
            row for row in body["coverage_gaps"] if row["locale"] == "hi"
        ]
        assert not [
            row for row in body["message_errors"] if row["locale"] == "hi"
        ]
        switch_row = next(
            row for row in body["locale_switch_rate"] if row["locale"] == "hi"
        )
        assert switch_row["active_users"] is None
        assert switch_row["locale_switches"] is None
        assert switch_row["switches_per_100_active_users"] is None
        assert switch_row["suppressed"] is True
        assert body["suppressed_rows"] > 0
        assert body["suppressed_cells"] > 0

    async def test_anonymous_repeats_count_one_visitor_and_suppress(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        device = _id("test-localization-device")
        for _ in range(5):
            await localization_seed.usage(
                "feature_usage", "hi", device_fingerprint=device
            )

        body = await _report(client, await localization_seed.admin_headers())
        hi = next(row for row in body["by_locale"] if row["locale"] == "hi")
        assert hi["active_users"] is None
        assert hi["feature_events"] is None
        assert hi["suppressed"] is True
        assert "active_users" in hi["suppressed_cells"]
        assert "feature_events" in hi["suppressed_cells"]
        assert body["summary"]["active_users"] is None
        assert body["summary"]["feature_events"] is None

    async def test_distinct_anonymous_devices_count_as_distinct_users(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        for _ in range(5):
            await localization_seed.usage(
                "feature_usage",
                "mr",
                device_fingerprint=_id("test-localization-device"),
            )
        body = await _report(client, await localization_seed.admin_headers())
        mr = next(row for row in body["by_locale"] if row["locale"] == "mr")
        assert mr["active_users"] == 5
        assert mr["feature_events"] == 5
        assert mr["suppressed"] is False

    async def test_identityless_rows_are_not_counted_as_active_users(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        for _ in range(5):
            await localization_seed.usage(
                "feature_usage", "te", identityless=True
            )
        body = await _report(client, await localization_seed.admin_headers())
        te = next(row for row in body["by_locale"] if row["locale"] == "te")
        assert te["active_users"] == 0
        assert te["feature_events"] == 5
        assert body["summary"]["active_users"] == 0
        assert body["summary"]["feature_events"] == 5

    async def test_complementary_suppression_hides_parent_when_child_error_is_hidden(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        users = [await localization_seed.user() for _ in range(5)]
        for user_id in users:
            await localization_seed.usage("page_view", "hi", user_id=user_id)
        for _ in range(5):
            await localization_seed.locale_event(
                "fallback_en",
                "hi",
                message_key="nav.dashboard",
                reason="missing_override",
            )
        # Second key has a hidden count (1): a visible parent fallback_en of 6
        # would let a caller subtract 5 from 6 to recover this hidden count.
        await localization_seed.locale_event(
            "fallback_en",
            "hi",
            message_key="auth.email",
            reason="missing_override",
        )

        body = await _report(client, await localization_seed.admin_headers())
        hi = next(row for row in body["by_locale"] if row["locale"] == "hi")
        assert hi["fallback_en"] is None
        assert "fallback_en" in hi["suppressed_cells"]
        assert hi["events"] is None
        assert hi["missing_keys"] == 0

        gaps = {
            (row["locale"], row["message_key"]): row for row in body["coverage_gaps"]
        }
        assert gaps[("hi", "nav.dashboard")]["fallback_en"] == 5
        assert gaps[("hi", "nav.dashboard")]["total"] == 5
        hidden_gap = gaps[("hi", "auth.email")]
        assert hidden_gap["fallback_en"] is None
        assert hidden_gap["total"] is None
        assert hidden_gap["suppressed"] is True
        assert body["summary"]["fallback_en"] is None

    async def test_complementary_suppression_hides_gap_when_reason_child_is_hidden(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        users = [await localization_seed.user() for _ in range(5)]
        for user_id in users:
            await localization_seed.usage("page_view", "hi", user_id=user_id)
        for _ in range(5):
            await localization_seed.locale_event(
                "missing_key",
                "hi",
                message_key="workspace.noSearchResults",
                reason="unknown_key",
            )
        # Same locale/key, second reason has count 1. A visible gap total of 6
        # would reveal it by subtraction from the visible reason row of 5.
        await localization_seed.locale_event(
            "missing_key",
            "hi",
            message_key="workspace.noSearchResults",
            reason="missing_override",
        )

        body = await _report(client, await localization_seed.admin_headers())
        gap = next(
            row
            for row in body["coverage_gaps"]
            if row["locale"] == "hi"
            and row["message_key"] == "workspace.noSearchResults"
        )
        assert gap["missing_key"] is None
        assert gap["total"] is None
        assert "missing_key" in gap["suppressed_cells"]
        assert gap["suppressed"] is True

        hi = next(row for row in body["by_locale"] if row["locale"] == "hi")
        assert hi["missing_keys"] is None
        assert "missing_keys" in hi["suppressed_cells"]
        assert hi["events"] is None
        assert body["summary"]["missing_keys"] is None

        errors = {
            (row["locale"], row["message_key"], row["reason"]): row
            for row in body["message_errors"]
        }
        visible = errors[("hi", "workspace.noSearchResults", "unknown_key")]
        assert visible["missing_key"] == 5
        assert visible["total"] == 5
        hidden = errors[("hi", "workspace.noSearchResults", "missing_override")]
        assert hidden["missing_key"] is None
        assert hidden["total"] is None

    async def test_hidden_cohort_drops_error_rows_even_when_error_count_is_large(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        users = [await localization_seed.user() for _ in range(2)]
        for user_id in users:
            await localization_seed.usage("page_view", "hi", user_id=user_id)
        for _ in range(5):
            await localization_seed.locale_event(
                "fallback_en",
                "hi",
                message_key="nav.dashboard",
                reason="missing_override",
            )
            await localization_seed.locale_event(
                "locale_switch", "hi", from_locale="en", reason="user_selected"
            )

        body = await _report(client, await localization_seed.admin_headers())
        hi = next(row for row in body["by_locale"] if row["locale"] == "hi")
        assert hi["active_users"] is None
        assert hi["fallback_en"] is None
        assert not [
            row for row in body["message_errors"] if row["locale"] == "hi"
        ]
        assert not [
            row for row in body["coverage_gaps"] if row["locale"] == "hi"
        ]
        switch_row = next(
            row for row in body["locale_switch_rate"] if row["locale"] == "hi"
        )
        assert switch_row["active_users"] is None
        assert switch_row["locale_switches"] is None
        assert switch_row["switches_per_100_active_users"] is None
        assert switch_row["suppressed"] is True

    async def test_switch_metric_can_exceed_100_when_visitors_switch_repeatedly(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        users = [await localization_seed.user() for _ in range(5)]
        for user_id in users:
            await localization_seed.usage("page_view", "hi", user_id=user_id)
        for _ in range(10):
            await localization_seed.locale_event(
                "locale_switch",
                "hi",
                from_locale="en",
                reason="user_selected",
            )

        body = await _report(client, await localization_seed.admin_headers())
        hi = next(row for row in body["by_locale"] if row["locale"] == "hi")
        assert hi["active_users"] == 5
        assert hi["locale_switches"] == 10
        assert hi["switches_per_100_active_users"] == 200.0
        switch_row = next(
            row for row in body["locale_switch_rate"] if row["locale"] == "hi"
        )
        assert switch_row["switches_per_100_active_users"] == 200.0
        definition = body["definitions"]["switches_per_100_active_users"].lower()
        assert "per 100 active users" in definition
        assert "not a percentage" in definition

    async def test_truncation_keeps_newest_events_not_oldest(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.services import localization_analytics_service as service_module

        monkeypatch.setattr(service_module, "MAX_EVENT_ROWS", 5)
        base = datetime(2019, 5, 3, 12, 0, tzinfo=timezone.utc)
        te_users = [await localization_seed.user() for _ in range(2)]
        hi_users = [await localization_seed.user() for _ in range(5)]
        for offset, user_id in enumerate(te_users):
            await localization_seed.usage(
                "page_view",
                "te",
                user_id=user_id,
                created_at=base + timedelta(minutes=offset),
            )
        for offset, user_id in enumerate(hi_users):
            await localization_seed.usage(
                "page_view",
                "hi",
                user_id=user_id,
                created_at=base + timedelta(minutes=10 + offset),
            )

        body = await _report(client, await localization_seed.admin_headers())
        assert body["truncated_events"] is True
        hi = next(row for row in body["by_locale"] if row["locale"] == "hi")
        te = next(row for row in body["by_locale"] if row["locale"] == "te")
        assert hi["active_users"] == 5
        assert hi["page_views"] == 5
        assert te["active_users"] == 0
        assert te["page_views"] == 0
        assert body["summary"]["page_views"] == 5

    async def test_extreme_dates_are_rejected_with_422(
        self,
        client: AsyncClient,
        localization_seed: LocalizationSeed,
    ) -> None:
        headers = await localization_seed.admin_headers()
        for params in (
            {"end_date": "9999-12-31"},
            {"start_date": "0001-01-01", "end_date": "9999-12-31"},
            {"start_date": "0001-01-01"},
            {"end_date": "0001-01-01"},
            {"start_date": "9999-12-31", "end_date": "9999-12-31"},
        ):
            response = await client.get(REPORT, params=params, headers=headers)
            assert response.status_code == 422, (params, response.text)

    async def test_period_filter_and_empty_range(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        users = [await localization_seed.user() for _ in range(5)]
        for user_id in users:
            await localization_seed.usage(
                "page_view",
                "te",
                user_id=user_id,
                created_at=DAY,
            )
        # Outside the requested window on both sides.
        for user_id in users:
            await localization_seed.usage(
                "page_view",
                "te",
                user_id=user_id,
                created_at=datetime(2019, 4, 30, 12, tzinfo=timezone.utc),
            )
            await localization_seed.usage(
                "page_view",
                "te",
                user_id=user_id,
                created_at=datetime(2019, 5, 8, 12, tzinfo=timezone.utc),
            )

        headers = await localization_seed.admin_headers()
        body = await _report(client, headers)
        te = next(row for row in body["by_locale"] if row["locale"] == "te")
        assert te["active_users"] == 5
        assert te["page_views"] == 5

        empty = await _report(
            client,
            headers,
            {"start_date": "2016-01-01", "end_date": "2016-01-02"},
        )
        assert empty["summary"]["active_users"] == 0
        assert empty["summary"]["page_views"] == 0
        assert empty["summary"]["locale_switches"] == 0
        assert empty["coverage_gaps"] == []
        assert empty["message_errors"] == []
        assert all(
            row["active_users"] == 0 and row["suppressed"] is False
            for row in empty["by_locale"]
        )

        invalid = await client.get(
            REPORT,
            params={"start_date": "2019-05-08", "end_date": "2019-05-01"},
            headers=headers,
        )
        assert invalid.status_code == 422, invalid.text

    async def test_internal_test_cohort_is_excluded_unless_included(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        localization_seed: LocalizationSeed,
    ) -> None:
        normal_users = [await localization_seed.user() for _ in range(5)]
        for user_id in normal_users:
            await localization_seed.usage("page_view", "pa", user_id=user_id)

        internal_user = await localization_seed.user(is_test_account=True)
        await localization_seed.usage(
            "page_view",
            "pa",
            user_id=internal_user,
            is_test_event=True,
        )
        for _ in range(5):
            await localization_seed.locale_event(
                "missing_key",
                "pa",
                message_key="nav.workspace",
                is_test_event=True,
            )

        headers = await localization_seed.admin_headers()
        default = await _report(client, headers)
        pa = next(row for row in default["by_locale"] if row["locale"] == "pa")
        assert pa["active_users"] == 5
        assert pa["page_views"] == 5
        assert pa["missing_keys"] == 0

        included = await _report(
            client,
            headers,
            {**RANGE, "include_internal": "true"},
        )
        pa_included = next(
            row for row in included["by_locale"] if row["locale"] == "pa"
        )
        assert pa_included["active_users"] == 6
        assert pa_included["page_views"] == 6
        assert pa_included["missing_keys"] == 5
        assert included["cohort"]["include_test_accounts"] is True

    async def test_non_admin_and_anonymous_callers_are_forbidden(
        self,
        client: AsyncClient,
        localization_seed: LocalizationSeed,
    ) -> None:
        headers = await localization_seed.session_headers(
            await localization_seed.user()
        )
        response = await client.get(REPORT, params=RANGE, headers=headers)
        assert response.status_code == 403, response.text

        response = await client.get(REPORT, params=RANGE)
        assert response.status_code in (401, 403), response.text
