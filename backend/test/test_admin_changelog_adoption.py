"""Changelog adoption analytics (#2161).

Covers the stable entry-id allowlist, consent-safe first-party tracking payload,
no IP/user-agent/content persistence, admin-only aggregation of views, unique
visitors and link click-through, UTC range filtering, five-visitor suppression,
internal/test cohort toggles, feature-adoption mapping, reconciliation and
privacy boundaries.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.changelog_catalog import (
    CHANGELOG_ACTIONS,
    CHANGELOG_CATALOG,
    CHANGELOG_CLICK_ACTION,
    CHANGELOG_ENTRY_IDS,
    CHANGELOG_INSTRUMENTED_FEATURE_KEYS,
    CHANGELOG_VIEW_ACTION,
    FEATURE_STATUS_NOT_INSTRUMENTED,
)

ADMIN_ENDPOINT = "/admin/analytics/changelog"
TRACK_ENDPOINT = "/analytics/track/changelog"
RANGE = {"start_date": "2026-01-01", "end_date": "2026-01-07"}
INSIDE = datetime(2026, 1, 3, 12, 0, tzinfo=timezone.utc)
AFTER = datetime(2026, 2, 10, 12, 0, tzinfo=timezone.utc)

SECRET_UA = "SECRET_USER_AGENT_2161_MUST_NOT_PERSIST"
SECRET_CONTENT = "SECRET_CHANGELOG_CONTENT_2161_MUST_NOT_LEAK"
SECRET_EMAIL = "SECRET_EMAIL_2161_MUST_NOT_LEAK"
SECRET_FINGERPRINT = "SECRET_FINGERPRINT_2161_MUST_NOT_LEAK"


def _marker() -> str:
    return uuid.uuid4().hex[:10]


def _email(prefix: str) -> str:
    return f"test_changelog_{prefix}_{uuid.uuid4().hex[:8]}@example.com"


async def _clear_changelog_events(db: AsyncSession) -> None:
    await db.execute(
        text(
            "DELETE FROM usage_analytics WHERE action = 'changelog_viewed' "
            "OR action = 'changelog_item_clicked'"
        )
    )
    await db.commit()


@pytest.fixture
async def clean_changelog_events(db_session: AsyncSession):
    await _clear_changelog_events(db_session)
    yield
    await _clear_changelog_events(db_session)


@pytest.fixture(autouse=True)
async def _cleanup_changelog_test_accounts(db_session: AsyncSession):
    """Remove test accounts/sessions so module tests cannot skew cohort counts."""

    async def clean() -> None:
        await db_session.execute(
            text(
                "DELETE FROM session WHERE \"userId\" IN "
                "(SELECT id::text FROM users WHERE email LIKE 'test_changelog_%')"
            )
        )
        await db_session.execute(
            text(
                "DELETE FROM usage_analytics WHERE user_id IN "
                "(SELECT id FROM users WHERE email LIKE 'test_changelog_%')"
            )
        )
        await db_session.execute(
            text("DELETE FROM users WHERE email LIKE 'test_changelog_%'")
        )
        await db_session.commit()

    await clean()
    yield
    await clean()


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
    is_test_account: bool = False,
) -> tuple[str, dict[str, str]]:
    user_id = str(uuid.uuid4())
    token = f"test_sess_changelog_{uuid.uuid4().hex}"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, is_test_account) "
            "VALUES (:id, :email, 'Changelog User', :role, true, 'pro', 'active', false, :is_test)"
        ),
        {
            "id": user_id,
            "email": _email(role),
            "role": role,
            "is_test": is_test_account,
        },
    )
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
    return user_id, {"Authorization": f"Bearer {token}"}


async def _seed_event(
    db: AsyncSession,
    *,
    entry_id: str | None,
    action: str,
    created_at: datetime,
    user_id: str | None = None,
    device_fingerprint: str | None = None,
    metadata_extra: dict[str, object] | None = None,
    is_test_event: bool = False,
) -> str:
    metadata: dict[str, object] = {}
    if entry_id is not None:
        metadata["entry_id"] = entry_id
        metadata["resource_type"] = "marketing"
    if metadata_extra:
        metadata.update(metadata_extra)
    event_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO usage_analytics "
            "(id, user_id, device_fingerprint, action, resource_type, event_metadata, "
            "ip_address, user_agent, is_test_event, created_at) "
            "VALUES (:id, :uid, :fp, :action, 'marketing', CAST(:metadata AS JSONB), "
            "NULL, NULL, :is_test, :created_at)"
        ),
        {
            "id": event_id,
            "uid": user_id,
            "fp": device_fingerprint,
            "action": action,
            "metadata": json.dumps(metadata),
            "is_test": is_test_event,
            "created_at": created_at,
        },
    )
    await db.commit()
    return event_id


def _row(payload: dict, entry_id: str) -> dict:
    for row in payload["entries"]:
        if row["entry_id"] == entry_id:
            return row
    raise AssertionError(f"entry {entry_id} missing")


class TestChangelogCatalogContract:
    def test_frontend_and_backend_entry_ids_stay_in_sync(self):
        frontend = Path(__file__).resolve().parents[2] / "frontend/src/data/changelog.ts"
        source = frontend.read_text(encoding="utf-8")
        ids = re.findall(r"^\s*id:\s*'([^']+)'", source, flags=re.MULTILINE)
        assert ids == [entry.entry_id for entry in CHANGELOG_CATALOG]
        assert len(ids) == len(set(ids))
        assert set(ids) == set(CHANGELOG_ENTRY_IDS)
        assert all(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", entry_id) for entry_id in ids)
        assert set(CHANGELOG_ACTIONS) == {CHANGELOG_VIEW_ACTION, CHANGELOG_CLICK_ACTION}
        ats = next(e for e in CHANGELOG_CATALOG if e.entry_id == "ats-score-card-page-count")
        assert ats.feature_status == FEATURE_STATUS_NOT_INSTRUMENTED
        assert "ats_score" not in CHANGELOG_INSTRUMENTED_FEATURE_KEYS
        assert "first-party" in (ats.feature_note or "")


class TestChangelogAccess:
    async def test_admin_only_access(self, client: AsyncClient, db_session: AsyncSession):
        _uid, user_headers = await _create_user(db_session, role="user")
        denied = await client.get(ADMIN_ENDPOINT, headers=user_headers)
        assert denied.status_code == 403

        _sid, support_headers = await _create_user(db_session, role="support")
        support_denied = await client.get(ADMIN_ENDPOINT, headers=support_headers)
        assert support_denied.status_code == 403

        anonymous = await client.get(ADMIN_ENDPOINT)
        assert anonymous.status_code == 401

        _aid, admin_headers = await _create_user(db_session, role="admin")
        allowed = await client.get(ADMIN_ENDPOINT, headers=admin_headers)
        assert allowed.status_code == 200, allowed.text


class TestChangelogTrackingEndpoint:
    async def test_view_and_click_store_allowlisted_metadata_without_ip_ua(
        self, client: AsyncClient, db_session: AsyncSession, clean_changelog_events
    ):
        response = await client.post(
            TRACK_ENDPOINT,
            json={
                "event": "view",
                "entry_id": "ats-score-card-page-count",
                "device_fingerprint": "test_changelog_fp_2161",
            },
            headers={"User-Agent": SECRET_UA, "X-Forwarded-For": "203.0.113.9"},
        )
        assert response.status_code == 201, response.text

        user_id, user_headers = await _create_user(db_session)
        click = await client.post(
            TRACK_ENDPOINT,
            json={"event": "click", "entry_id": "overleaf-style-studio-rebuild"},
            headers={**user_headers, "User-Agent": SECRET_UA},
        )
        assert click.status_code == 201, click.text

        rows = (
            await db_session.execute(
                text(
                    "SELECT user_id, device_fingerprint, action, resource_type, "
                    "event_metadata, ip_address, user_agent FROM usage_analytics "
                    "WHERE action IN ('changelog_viewed', 'changelog_item_clicked') "
                    "ORDER BY created_at ASC"
                )
            )
        ).all()
        assert len(rows) == 2
        by_action = {row.action: row for row in rows}

        view = by_action[CHANGELOG_VIEW_ACTION]
        assert view.resource_type == "marketing"
        assert view.event_metadata["entry_id"] == "ats-score-card-page-count"
        assert view.device_fingerprint == "test_changelog_fp_2161"
        assert view.user_id is None
        assert view.ip_address is None
        assert view.user_agent is None
        assert SECRET_UA not in json.dumps(view.event_metadata)

        clicked = by_action[CHANGELOG_CLICK_ACTION]
        assert clicked.resource_type == "marketing"
        assert clicked.event_metadata["entry_id"] == "overleaf-style-studio-rebuild"
        assert set(clicked.event_metadata) == {"entry_id"}
        assert str(clicked.user_id) == user_id
        assert clicked.ip_address is None
        assert clicked.user_agent is None

    async def test_query_parameter_payload_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession, clean_changelog_events
    ):
        response = await client.post(
            f"{TRACK_ENDPOINT}?event=click&entry_id=byok-provider-enhancements"
            "&device_fingerprint=test_changelog_query_2161",
            headers={"User-Agent": SECRET_UA},
        )
        assert response.status_code == 422
        count = (
            await db_session.execute(
                text(
                    "SELECT COUNT(*) FROM usage_analytics "
                    "WHERE action IN ('changelog_viewed', 'changelog_item_clicked')"
                )
            )
        ).scalar()
        assert count == 0

    async def test_rejects_unknown_entry_extra_fields_bad_event_and_bad_fingerprint(
        self, client: AsyncClient, db_session: AsyncSession, clean_changelog_events
    ):
        unknown = await client.post(
            TRACK_ENDPOINT,
            json={"event": "view", "entry_id": "attacker-arbitrary-entry"},
            headers=await _admin_only_headers(db_session),
        )
        assert unknown.status_code == 422

        extra = await client.post(
            TRACK_ENDPOINT,
            json={
                "event": "view",
                "entry_id": "ats-score-card-page-count",
                "title": SECRET_CONTENT,
                "content": SECRET_CONTENT,
                "email": SECRET_EMAIL,
            },
        )
        assert extra.status_code == 422

        bad_event = await client.post(
            TRACK_ENDPOINT,
            json={"event": "purchase", "entry_id": "ats-score-card-page-count"},
        )
        assert bad_event.status_code == 422

        bad_fingerprint = await client.post(
            TRACK_ENDPOINT,
            json={
                "event": "view",
                "entry_id": "ats-score-card-page-count",
                "device_fingerprint": "line\nbreak",
            },
        )
        assert bad_fingerprint.status_code == 422

        too_long = await client.post(
            TRACK_ENDPOINT,
            json={
                "event": "view",
                "entry_id": "ats-score-card-page-count",
                "device_fingerprint": "x" * 256,
            },
        )
        assert too_long.status_code == 422

        generic = await client.post(
            "/analytics/track",
            json={"event_type": CHANGELOG_VIEW_ACTION, "metadata": {"entry_id": "x"}},
        )
        assert generic.status_code == 422

        count = (
            await db_session.execute(
                text(
                    "SELECT COUNT(*) FROM usage_analytics "
                    "WHERE action IN ('changelog_viewed', 'changelog_item_clicked')"
                )
            )
        ).scalar()
        assert count == 0


async def _admin_only_headers(db: AsyncSession) -> dict[str, str]:
    _uid, headers = await _create_user(db, role="admin")
    return headers


class TestChangelogAggregation:
    async def test_views_unique_visitors_clicks_and_feature_adoption(
        self, client: AsyncClient, db_session: AsyncSession, clean_changelog_events
    ):
        marker = _marker()
        entry_id = "overleaf-style-studio-rebuild"
        users = [await _create_user(db_session) for _ in range(5)]
        user_ids = [item[0] for item in users]

        # 7 distinct visitors: 5 authenticated users + 2 anonymous fingerprints.
        # One authenticated user views twice, so views=8 and unique_visitors=7.
        for user_id in user_ids:
            await _seed_event(
                db_session,
                entry_id=entry_id,
                action=CHANGELOG_VIEW_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )
        await _seed_event(
            db_session,
            entry_id=entry_id,
            action=CHANGELOG_VIEW_ACTION,
            created_at=INSIDE + timedelta(hours=1),
            user_id=user_ids[0],
        )
        for suffix in ("a", "b"):
            await _seed_event(
                db_session,
                entry_id=entry_id,
                action=CHANGELOG_VIEW_ACTION,
                created_at=INSIDE,
                device_fingerprint=f"test_changelog_{marker}_{suffix}",
            )

        # Five unique clickers (4 signed-in + 1 anonymous), one clicks twice
        # => clicks=6, unique_clickers=5, CTR=5/7*100.
        for user_id in user_ids[:4]:
            await _seed_event(
                db_session,
                entry_id=entry_id,
                action=CHANGELOG_CLICK_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )
        await _seed_event(
            db_session,
            entry_id=entry_id,
            action=CHANGELOG_CLICK_ACTION,
            created_at=INSIDE,
            user_id=user_ids[1],
        )
        await _seed_event(
            db_session,
            entry_id=entry_id,
            action=CHANGELOG_CLICK_ACTION,
            created_at=INSIDE,
            device_fingerprint=f"test_changelog_{marker}_a",
        )

        # All 5 signed-in viewers also used compilation in the same window.
        # Adoption denominator is signed-in viewers (5), not all viewers (7),
        # so the rate is 100.0 rather than 71.43.
        for user_id in user_ids:
            await _seed_event(
                db_session,
                entry_id=None,
                action="feature_usage",
                created_at=INSIDE,
                user_id=user_id,
                metadata_extra={"feature": "compile"},
            )
        # Out-of-range feature event for a viewer must not count.
        await _seed_event(
            db_session,
            entry_id=None,
            action="feature_usage",
            created_at=AFTER,
            user_id=user_ids[0],
            metadata_extra={"feature": "compile"},
        )
        # Feature event for a non-viewer must not count.
        outsider_id, _ = await _create_user(db_session)
        await _seed_event(
            db_session,
            entry_id=None,
            action="feature_usage",
            created_at=INSIDE,
            user_id=outsider_id,
            metadata_extra={"feature": "compile"},
        )
        # Anonymous feature rows are excluded from both numerator and denominator.
        await _seed_event(
            db_session,
            entry_id=None,
            action="feature_usage",
            created_at=INSIDE,
            device_fingerprint=f"test_changelog_{marker}_a",
            metadata_extra={"feature": "compile"},
        )

        admin = await _admin_only_headers(db_session)
        response = await client.get(
            ADMIN_ENDPOINT, params=RANGE, headers=admin
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        row = _row(payload, entry_id)

        assert row["state"] == "visible"
        assert row["suppressed"] is False
        assert row["views"] == 8
        assert row["unique_visitors"] == 7
        assert row["clicks"] == 6
        assert row["unique_clickers"] == 5
        assert row["click_through_rate"] == 71.43
        assert row["last_event_at"] is not None
        assert row["feature_adoption"]["status"] == "instrumented"
        assert row["feature_adoption"]["adopted_visitors"] == 5
        assert row["feature_adoption"]["adoption_rate"] == 100.0
        assert row["feature_adoption"]["suppressed"] is False

        assert payload["minimum_cohort_size"] == 5
        assert payload["totals"]["views"] == 8
        assert payload["totals"]["clicks"] == 6
        assert payload["reconciliation"]["reported_views"] == 8
        assert payload["reconciliation"]["reported_clicks"] == 6
        for removed in (
            "source_views",
            "source_clicks",
            "suppressed_views",
            "suppressed_clicks",
            "reconciled",
        ):
            assert removed not in payload["reconciliation"]
        assert "signed-in viewers" in payload["definitions"]["feature_adoption"]
        assert "anonymous" in payload["definitions"]["feature_adoption"].lower()
        assert "two identities" in payload["definitions"]["unique_visitors"]
        assert "two distinct identities" in payload["definitions"]["identity_linking"]

        # Date range is respected: events outside the explicit window are absent.
        outside = await client.get(
            ADMIN_ENDPOINT,
            params={"start_date": "2025-10-01", "end_date": "2025-10-31"},
            headers=admin,
        )
        assert outside.status_code == 200, outside.text
        outside_row = _row(outside.json(), entry_id)
        assert outside_row["state"] == "no_activity"
        assert outside_row["views"] == 0
        assert outside_row["unique_visitors"] == 0

        # Explicit range over old + after events shows no in-range changelog
        # activity and no out-of-range feature adoption.
        after = await client.get(
            ADMIN_ENDPOINT,
            params={"start_date": "2026-02-01", "end_date": "2026-02-28"},
            headers=admin,
        )
        after_row = _row(after.json(), entry_id)
        assert after_row["state"] == "no_activity"
        assert after_row["views"] == 0
        assert after_row["feature_adoption"]["adopted_visitors"] == 0
        assert after_row["feature_adoption"]["adoption_rate"] is None

    async def test_suppression_hides_metrics_for_small_cohort(
        self, client: AsyncClient, db_session: AsyncSession, clean_changelog_events
    ):
        entry_id = "overleaf-style-studio-rebuild"
        users = [await _create_user(db_session) for _ in range(3)]
        for user_id, _headers in users:
            await _seed_event(
                db_session,
                entry_id=entry_id,
                action=CHANGELOG_VIEW_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )
        await _seed_event(
            db_session,
            entry_id=entry_id,
            action=CHANGELOG_VIEW_ACTION,
            created_at=INSIDE,
            user_id=users[0][0],
        )
        await _seed_event(
            db_session,
            entry_id=entry_id,
            action=CHANGELOG_CLICK_ACTION,
            created_at=INSIDE,
            user_id=users[1][0],
        )
        await _seed_event(
            db_session,
            entry_id=None,
            action="compile",
            created_at=INSIDE,
            user_id=users[2][0],
        )

        admin = await _admin_only_headers(db_session)
        response = await client.get(ADMIN_ENDPOINT, params=RANGE, headers=admin)
        assert response.status_code == 200, response.text
        payload = response.json()
        row = _row(payload, entry_id)

        assert row["state"] == "suppressed"
        assert row["suppressed"] is True
        assert row["suppression_reason"] == "minimum_cohort"
        assert row["views"] is None
        assert row["unique_visitors"] is None
        assert row["clicks"] is None
        assert row["unique_clickers"] is None
        assert row["click_through_rate"] is None
        assert row["last_event_at"] is None
        assert row["feature_adoption"]["adopted_visitors"] is None
        assert row["feature_adoption"]["adoption_rate"] is None
        assert row["feature_adoption"]["suppressed"] is True

        assert payload["suppressed"] is True
        assert payload["suppressed_entries"] == 1
        assert payload["totals"]["views"] == 0
        assert payload["totals"]["clicks"] == 0
        assert payload["reconciliation"]["reported_views"] == 0
        assert payload["reconciliation"]["reported_clicks"] == 0
        for removed in (
            "source_views",
            "source_clicks",
            "suppressed_views",
            "suppressed_clicks",
            "reconciled",
        ):
            assert removed not in payload["reconciliation"]

        no_activity = _row(payload, "admin-control-plane")
        assert no_activity["state"] == "no_activity"
        assert no_activity["views"] == 0
        assert no_activity["unique_visitors"] == 0
        assert no_activity["clicks"] == 0
        assert no_activity["click_through_rate"] == 0.0
        assert no_activity["feature_adoption"]["status"] == "not_mapped"
        assert no_activity["feature_adoption"]["adopted_visitors"] is None

        ats = _row(payload, "ats-score-card-page-count")
        assert ats["feature_adoption"]["status"] == "not_instrumented"
        assert ats["feature_adoption"]["adopted_visitors"] is None
        assert "PostHog only" in ats["feature_adoption"]["reason"]

        byok = _row(payload, "byok-provider-enhancements")
        assert byok["feature_adoption"]["status"] == "not_instrumented"
        assert byok["feature_adoption"]["adopted_visitors"] is None
        assert "no first-party usage_analytics feature event" in byok["feature_adoption"]["reason"]

    async def test_click_only_entry_is_suppressed_even_without_viewers(
        self, client: AsyncClient, db_session: AsyncSession, clean_changelog_events
    ):
        entry_id = "overleaf-style-studio-rebuild"
        users = [await _create_user(db_session) for _ in range(5)]
        for user_id, _headers in users:
            await _seed_event(
                db_session,
                entry_id=entry_id,
                action=CHANGELOG_CLICK_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )

        admin = await _admin_only_headers(db_session)
        response = await client.get(ADMIN_ENDPOINT, params=RANGE, headers=admin)
        assert response.status_code == 200, response.text
        payload = response.json()
        row = _row(payload, entry_id)

        assert row["state"] == "suppressed"
        assert row["suppressed"] is True
        assert row["suppression_reason"] == "minimum_cohort"
        for field in (
            "views",
            "unique_visitors",
            "clicks",
            "unique_clickers",
            "click_through_rate",
            "last_event_at",
        ):
            assert row[field] is None, field
        assert row["feature_adoption"]["adopted_visitors"] is None
        assert row["feature_adoption"]["suppressed"] is True
        assert payload["totals"]["views"] == 0
        assert payload["totals"]["clicks"] == 0
        assert payload["suppressed_entries"] == 1

    async def test_visible_entry_with_small_clicker_cohort_withholds_clicks(
        self, client: AsyncClient, db_session: AsyncSession, clean_changelog_events
    ):
        entry_id = "overleaf-style-studio-rebuild"
        users = [await _create_user(db_session) for _ in range(5)]
        for user_id, _headers in users:
            await _seed_event(
                db_session,
                entry_id=entry_id,
                action=CHANGELOG_VIEW_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )
        # 2 unique clickers, clicking 3 times total.
        for user_id in (users[0][0], users[1][0]):
            await _seed_event(
                db_session,
                entry_id=entry_id,
                action=CHANGELOG_CLICK_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )
        await _seed_event(
            db_session,
            entry_id=entry_id,
            action=CHANGELOG_CLICK_ACTION,
            created_at=INSIDE,
            user_id=users[0][0],
        )

        admin = await _admin_only_headers(db_session)
        response = await client.get(ADMIN_ENDPOINT, params=RANGE, headers=admin)
        assert response.status_code == 200, response.text
        payload = response.json()
        row = _row(payload, entry_id)

        assert row["state"] == "visible"
        assert row["suppressed"] is False
        assert row["views"] == 5
        assert row["unique_visitors"] == 5
        assert row["clicks"] is None
        assert row["unique_clickers"] is None
        assert row["click_through_rate"] is None
        assert row["last_event_at"] is not None
        # Withheld click metrics must not leak into totals.
        assert payload["totals"]["views"] == 5
        assert payload["totals"]["clicks"] == 0
        assert payload["reconciliation"]["reported_clicks"] == 0

    async def test_small_adopter_cohort_withholds_adoption_values(
        self, client: AsyncClient, db_session: AsyncSession, clean_changelog_events
    ):
        entry_id = "overleaf-style-studio-rebuild"
        users = [await _create_user(db_session) for _ in range(5)]
        for user_id, _headers in users:
            await _seed_event(
                db_session,
                entry_id=entry_id,
                action=CHANGELOG_VIEW_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )
        # Only 2 of the 5 signed-in viewers used compile in the window.
        for user_id in (users[0][0], users[1][0]):
            await _seed_event(
                db_session,
                entry_id=None,
                action="feature_usage",
                created_at=INSIDE,
                user_id=user_id,
                metadata_extra={"feature": "compile"},
            )

        admin = await _admin_only_headers(db_session)
        response = await client.get(ADMIN_ENDPOINT, params=RANGE, headers=admin)
        assert response.status_code == 200, response.text
        payload = response.json()
        row = _row(payload, entry_id)

        assert row["state"] == "visible"
        assert row["views"] == 5
        assert row["feature_adoption"]["status"] == "instrumented"
        assert row["feature_adoption"]["adopted_visitors"] is None
        assert row["feature_adoption"]["adoption_rate"] is None
        assert row["feature_adoption"]["suppressed"] is True
        assert row["feature_adoption"]["reason"] == "minimum_cohort"

    async def test_totals_exclude_suppressed_and_withheld_metrics(
        self, client: AsyncClient, db_session: AsyncSession, clean_changelog_events
    ):
        visible_entry = "overleaf-style-studio-rebuild"
        suppressed_entry = "premium-frontend-system"
        withheld_clicks_entry = "guided-optimization-project-import"
        click_only_entry = "byok-provider-enhancements"
        users = [await _create_user(db_session) for _ in range(5)]
        user_ids = [item[0] for item in users]

        # Visible entry: 5 views, 5 unique clickers (each clicks once).
        for user_id in user_ids:
            await _seed_event(
                db_session,
                entry_id=visible_entry,
                action=CHANGELOG_VIEW_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )
            await _seed_event(
                db_session,
                entry_id=visible_entry,
                action=CHANGELOG_CLICK_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )

        # Suppressed entry: 4 views + 4 clicks from the same 4 users.
        for user_id in user_ids[:4]:
            await _seed_event(
                db_session,
                entry_id=suppressed_entry,
                action=CHANGELOG_VIEW_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )
            await _seed_event(
                db_session,
                entry_id=suppressed_entry,
                action=CHANGELOG_CLICK_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )

        # Visible viewer cohort (5) but small clicker group (2).
        for user_id in user_ids:
            await _seed_event(
                db_session,
                entry_id=withheld_clicks_entry,
                action=CHANGELOG_VIEW_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )
        for user_id in user_ids[:2]:
            await _seed_event(
                db_session,
                entry_id=withheld_clicks_entry,
                action=CHANGELOG_CLICK_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )

        # Click-only entry with 5 clickers and 0 viewers.
        for user_id in user_ids:
            await _seed_event(
                db_session,
                entry_id=click_only_entry,
                action=CHANGELOG_CLICK_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )

        admin = await _admin_only_headers(db_session)
        response = await client.get(ADMIN_ENDPOINT, params=RANGE, headers=admin)
        assert response.status_code == 200, response.text
        payload = response.json()

        assert payload["totals"]["views"] == 10
        assert payload["totals"]["clicks"] == 5
        assert payload["reconciliation"]["reported_views"] == 10
        assert payload["reconciliation"]["reported_clicks"] == 5
        assert payload["suppressed_entries"] == 2
        reported_entry_views = sum(
            row["views"] for row in payload["entries"] if row["views"] is not None
        )
        reported_entry_clicks = sum(
            row["clicks"] for row in payload["entries"] if row["clicks"] is not None
        )
        assert reported_entry_views == payload["totals"]["views"]
        assert reported_entry_clicks == payload["totals"]["clicks"]

        for removed in (
            "source_views",
            "source_clicks",
            "suppressed_views",
            "suppressed_clicks",
            "reconciled",
        ):
            assert removed not in payload["reconciliation"]
        serialized = json.dumps(payload["reconciliation"])
        assert "suppressed_views" not in serialized
        assert "source_views" not in serialized

    async def test_internal_cohort_excluded_by_default_and_includable(
        self, client: AsyncClient, db_session: AsyncSession, clean_changelog_events
    ):
        entry_id = "guided-optimization-project-import"
        live_users = [await _create_user(db_session) for _ in range(5)]
        for user_id, _headers in live_users:
            await _seed_event(
                db_session,
                entry_id=entry_id,
                action=CHANGELOG_VIEW_ACTION,
                created_at=INSIDE,
                user_id=user_id,
            )
        internal_id, _ = await _create_user(db_session, is_test_account=True)
        await _seed_event(
            db_session,
            entry_id=entry_id,
            action=CHANGELOG_VIEW_ACTION,
            created_at=INSIDE,
            user_id=internal_id,
        )
        await _seed_event(
            db_session,
            entry_id=entry_id,
            action=CHANGELOG_VIEW_ACTION,
            created_at=INSIDE,
            device_fingerprint="test_changelog_internal_event_flag",
            is_test_event=True,
        )

        admin = await _admin_only_headers(db_session)
        default = await client.get(ADMIN_ENDPOINT, params=RANGE, headers=admin)
        assert default.status_code == 200, default.text
        default_row = _row(default.json(), entry_id)
        assert default_row["views"] == 5
        assert default_row["unique_visitors"] == 5

        included = await client.get(
            ADMIN_ENDPOINT,
            params={**RANGE, "include_internal": "true"},
            headers=admin,
        )
        assert included.status_code == 200, included.text
        included_payload = included.json()
        included_row = _row(included_payload, entry_id)
        assert included_row["views"] == 7
        assert included_row["unique_visitors"] == 7
        assert included_payload["filters"]["include_internal"] is True

    async def test_response_is_aggregate_only_and_never_leaks_metadata_or_identities(
        self, client: AsyncClient, db_session: AsyncSession, clean_changelog_events
    ):
        entry_id = "premium-frontend-system"
        users = [await _create_user(db_session) for _ in range(5)]
        for index, (user_id, _headers) in enumerate(users):
            await _seed_event(
                db_session,
                entry_id=entry_id,
                action=CHANGELOG_VIEW_ACTION,
                created_at=INSIDE,
                user_id=user_id,
                device_fingerprint=f"{SECRET_FINGERPRINT}_{index}",
                metadata_extra={
                    "email": SECRET_EMAIL,
                    "content": SECRET_CONTENT,
                    "prompt": SECRET_CONTENT,
                    "title": SECRET_CONTENT,
                },
            )
        for index in range(5):
            await _seed_event(
                db_session,
                entry_id=entry_id,
                action=CHANGELOG_CLICK_ACTION,
                created_at=INSIDE,
                device_fingerprint=f"{SECRET_FINGERPRINT}_click_{index}",
            )
        # Unmatched/unknown entry ids are counted only in reconciliation.
        await _seed_event(
            db_session,
            entry_id="unknown-legacy-entry",
            action=CHANGELOG_VIEW_ACTION,
            created_at=INSIDE,
            device_fingerprint="test_changelog_unmatched",
        )

        admin = await _admin_only_headers(db_session)
        response = await client.get(ADMIN_ENDPOINT, params=RANGE, headers=admin)
        assert response.status_code == 200, response.text
        payload = response.json()
        body = response.text

        for secret in (
            SECRET_EMAIL,
            SECRET_CONTENT,
            SECRET_FINGERPRINT,
            SECRET_UA,
            "unknown-legacy-entry",
        ):
            assert secret not in body
        assert "@example.com" not in body
        assert "test_sess_" not in body
        for row in payload["entries"]:
            assert "user_id" not in row
            assert "device_fingerprint" not in row
            assert "metadata" not in row
            assert "ip_address" not in row
            assert "user_agent" not in row
        assert payload["privacy"]["aggregate_only"] is True
        assert payload["privacy"]["pii_returned"] is False
        assert payload["privacy"]["stores_network_metadata"] is False
        assert payload["privacy"]["stores_browser_agent"] is False
        assert payload["privacy"]["stores_free_form_text"] is False
        assert "user_id" not in body
        assert "device_fingerprint" not in body
        assert "ip_address" not in body
        assert "user_agent" not in body
        assert payload["reconciliation"]["unmatched_views"] == 1
        row = _row(payload, entry_id)
        assert row["views"] == 5
        assert row["unique_visitors"] == 5
        assert row["clicks"] == 5
        assert row["unique_clickers"] == 5
        assert row["click_through_rate"] == 100.0

    async def test_invalid_ranges_are_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        admin = await _admin_only_headers(db_session)
        reversed_range = await client.get(
            ADMIN_ENDPOINT,
            params={"start_date": "2026-02-01", "end_date": "2026-01-01"},
            headers=admin,
        )
        assert reversed_range.status_code == 422

        too_long = await client.get(
            ADMIN_ENDPOINT,
            params={"start_date": "2024-01-01", "end_date": "2026-08-20"},
            headers=admin,
        )
        assert too_long.status_code == 422

        bad_days = await client.get(ADMIN_ENDPOINT, params={"days": 0}, headers=admin)
        assert bad_days.status_code == 422

        extreme_end = await client.get(
            ADMIN_ENDPOINT,
            params={"start_date": "9999-01-01", "end_date": "9999-12-31"},
            headers=admin,
        )
        assert extreme_end.status_code == 422

        extreme_default_end = await client.get(
            ADMIN_ENDPOINT,
            params={"end_date": "9999-12-31"},
            headers=admin,
        )
        assert extreme_default_end.status_code == 422

        extreme_min = await client.get(
            ADMIN_ENDPOINT,
            params={"end_date": "0001-01-01"},
            headers=admin,
        )
        assert extreme_min.status_code == 422
