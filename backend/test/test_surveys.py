"""In-app NPS/CSAT surveys (issue #2159).

Covers auth and eligibility targeting, consent verification, score ranges,
duplicate prevention, dismissals/cooldowns, rate limiting, aggregate-only admin
analytics with NPS/CSAT math and complementary suppression, optimistic admin
mutations with audit, migration shape and pseudonymous privacy handling.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import models
from app.services import survey_service

ELIGIBLE = "/surveys/eligible"
ADMIN = "/admin/surveys"
ADMIN_ANALYTICS = "/admin/analytics/surveys"
NOW = datetime.now(timezone.utc)
FORBIDDEN_RESPONSE_COLUMNS = {
    "user_id",
    "email",
    "ip_address",
    "user_agent",
    "comment",
    "feedback",
    "response_text",
    "free_text",
    "anonymous_id",
    "session_id",
}


def _id(prefix: str = "test-survey") -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def _resp_key(seed: str = "response") -> str:
    return hashlib.sha256(f"{seed}:{uuid.uuid4().hex}".encode()).hexdigest()


async def _ensure_survey_tables(db: AsyncSession) -> None:
    connection = await db.connection()
    tables = [
        models.SurveyDefinition.__table__,
        models.SurveyResponse.__table__,
        models.SurveyDismissal.__table__,
    ]
    await connection.run_sync(
        lambda sync_connection: models.Base.metadata.create_all(
            sync_connection, tables=tables, checkfirst=True
        )
    )
    await db.commit()


class SurveySeed:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.user_ids: list[str] = []
        self.survey_ids: list[str] = []
        self.markers: set[str] = set()

    async def ensure(self) -> None:
        await _ensure_survey_tables(self.db)

    async def user(
        self,
        *,
        role: str = "user",
        plan: str = "free",
        status: str = "active",
    ) -> str:
        user_id = str(uuid.uuid4())
        await self.db.execute(
            text(
                "INSERT INTO users (id, email, name, role, email_verified, "
                "subscription_plan, subscription_status, trial_used, created_at) "
                "VALUES (:id, :email, 'Survey User', :role, true, :plan, :status, false, :created)"
            ),
            {
                "id": user_id,
                "email": f"test_survey_{user_id.replace('-', '')}@example.com",
                "role": role,
                "plan": plan,
                "status": status,
                "created": NOW,
            },
        )
        self.user_ids.append(user_id)
        await self.db.commit()
        return user_id

    async def headers(self, user_id: str) -> dict[str, str]:
        token = f"test_sess_survey_{uuid.uuid4().hex}"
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

    async def user_headers(
        self, *, role: str = "user", plan: str = "free"
    ) -> tuple[str, dict[str, str]]:
        user_id = await self.user(role=role, plan=plan)
        return user_id, await self.headers(user_id)

    async def admin_headers(self) -> tuple[str, dict[str, str]]:
        return await self.user_headers(role="admin")

    async def consent(
        self,
        *,
        anonymous_id: str | None = None,
        session_id: str | None = None,
        decision: str = "granted",
        created_at: datetime | None = None,
    ) -> None:
        action = {
            "granted": "consent_granted",
            "denied": "consent_denied",
            "withdrawn": "consent_withdrawn",
        }[decision]
        metadata: dict[str, object] = {
            "decision": decision,
            "surface": "banner",
            "source": "first_party_consent",
            "event_id": _id("test-survey-consent"),
        }
        if anonymous_id:
            metadata["anonymous_id"] = anonymous_id
            self.markers.add(anonymous_id)
        if session_id:
            metadata["session_id"] = session_id
            self.markers.add(session_id)
        await self.db.execute(
            text(
                "INSERT INTO usage_analytics "
                "(id, user_id, action, resource_type, event_metadata, created_at) "
                "VALUES (:id, NULL, :action, 'consent', CAST(:metadata AS JSONB), :created)"
            ),
            {
                "id": str(uuid.uuid4()),
                "action": action,
                "metadata": json.dumps(metadata),
                "created": created_at or (NOW - timedelta(minutes=5)),
            },
        )
        await self.db.commit()

    def payload(self, key: str, **overrides) -> dict:
        payload = {
            "key": key,
            "name": "Product feedback survey",
            "prompt": "How likely are you to recommend Latexy to a colleague?",
            "kind": "nps",
            "status": "active",
            "target_plan_families": [],
            "target_feature_keys": [],
            "trigger_event": "page_view",
            "surface": "dashboard",
            "cooldown_days": 30,
            "display_cap": 1,
            "reason": "Create an in-app survey for testing",
        }
        payload.update(overrides)
        return payload

    async def create(
        self,
        client: AsyncClient,
        headers: dict[str, str],
        *,
        key: str | None = None,
        **overrides,
    ) -> dict:
        survey_key = key or f"test_survey_{uuid.uuid4().hex[:12]}"
        response = await client.post(
            ADMIN,
            headers=headers,
            json=self.payload(survey_key, **overrides),
        )
        assert response.status_code == 201, response.text
        body = response.json()
        self.survey_ids.append(body["id"])
        return body

    async def insert_response(
        self,
        survey_id: str,
        *,
        score: int,
        created_at: datetime,
        plan_family: str = "free",
        feature_key: str | None = None,
        respondent_seed: str | None = None,
    ) -> None:
        self.db.add(
            models.SurveyResponse(
                id=str(uuid.uuid4()),
                survey_id=survey_id,
                respondent_key=_resp_key(respondent_seed or "analytics"),
                score=score,
                plan_family=plan_family,
                feature_key=feature_key,
                trigger_event="page_view",
                surface="dashboard",
                consent_evidence="anonymous_id",
                consent_verified_at=created_at,
                created_at=created_at,
            )
        )
        await self.db.commit()

    async def cleanup(self) -> None:
        await self.db.rollback()
        if self.survey_ids:
            await self.db.execute(
                text(
                    "DELETE FROM survey_definitions WHERE id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"ids": self.survey_ids},
            )
        await self.db.execute(
            text(
                "DELETE FROM usage_analytics "
                "WHERE event_metadata->>'event_id' LIKE 'test-survey-%' "
                "OR event_metadata->>'anonymous_id' LIKE 'test-survey-%' "
                "OR event_metadata->>'session_id' LIKE 'test-survey-%'"
            )
        )
        if self.user_ids:
            ids = {"ids": self.user_ids}
            await self.db.execute(
                text('DELETE FROM session WHERE "userId" = ANY(:ids)'), ids
            )
            await self.db.execute(
                text("DELETE FROM users WHERE id = ANY(CAST(:ids AS uuid[]))"), ids
            )
        await self.db.commit()


@pytest.fixture
async def survey_seed(db_session: AsyncSession):
    seed = SurveySeed(db_session)
    await seed.ensure()
    yield seed
    await seed.cleanup()


class TestDefinitionAdmin:
    async def test_create_update_archive_require_admin_reason_version_and_audit(
        self, client: AsyncClient, survey_seed: SurveySeed, db_session: AsyncSession
    ) -> None:
        admin_id, admin_headers = await survey_seed.admin_headers()
        _user_id, user_headers = await survey_seed.user_headers()

        assert (await client.get(ADMIN)).status_code == 401
        assert (await client.get(ADMIN, headers=user_headers)).status_code == 403
        assert (
            await client.post(ADMIN, headers=user_headers, json=survey_seed.payload("test_survey_denied"))
        ).status_code == 403

        created = await survey_seed.create(client, admin_headers)
        assert created["version"] == 1
        assert created["status"] == "active"
        assert created["activated_at"] is not None
        assert created["created_by"] == admin_id
        assert created["updated_by"] == admin_id

        duplicate = await client.post(
            ADMIN,
            headers=admin_headers,
            json=survey_seed.payload(created["key"]),
        )
        assert duplicate.status_code == 409, duplicate.text

        invalid_feature = await client.post(
            ADMIN,
            headers=admin_headers,
            json=survey_seed.payload(
                "test_survey_badfeature", target_feature_keys=["not_a_feature"]
            ),
        )
        assert invalid_feature.status_code == 422
        invalid_plan = await client.post(
            ADMIN,
            headers=admin_headers,
            json=survey_seed.payload(
                "test_survey_badplan", target_plan_families=["enterprise"]
            ),
        )
        assert invalid_plan.status_code == 422
        invalid_slug = await client.post(
            ADMIN,
            headers=admin_headers,
            json=survey_seed.payload("Bad Slug!"),
        )
        assert invalid_slug.status_code == 422
        missing_reason = await client.post(
            ADMIN,
            headers=admin_headers,
            json={
                key: value
                for key, value in survey_seed.payload("test_survey_noreason").items()
                if key != "reason"
            },
        )
        assert missing_reason.status_code == 422

        updated_resp = await client.patch(
            f"{ADMIN}/{created['id']}",
            headers=admin_headers,
            json={
                "expected_version": 1,
                "reason": "Pause during the launch freeze",
                "name": "Updated survey name",
                "status": "paused",
                "cooldown_days": 14,
            },
        )
        assert updated_resp.status_code == 200, updated_resp.text
        updated = updated_resp.json()
        assert updated["version"] == 2
        assert updated["status"] == "paused"
        assert updated["name"] == "Updated survey name"
        assert updated["cooldown_days"] == 14

        stale = await client.patch(
            f"{ADMIN}/{created['id']}",
            headers=admin_headers,
            json={
                "expected_version": 1,
                "reason": "Stale write should not win",
                "name": "Stale name",
            },
        )
        assert stale.status_code == 409, stale.text

        audit_rows = (
            await db_session.execute(
                select(models.AdminAuditLog)
                .where(models.AdminAuditLog.target_id == created["id"])
                .order_by(models.AdminAuditLog.created_at, models.AdminAuditLog.id)
            )
        ).scalars().all()
        actions = [row.action for row in audit_rows]
        assert actions == ["admin.survey.create", "admin.survey.update"]
        assert all(row.reason for row in audit_rows)
        assert audit_rows[0].after_state["status"] == "active"
        assert audit_rows[1].before_state["status"] == "active"
        assert audit_rows[1].after_state["status"] == "paused"

        archive = await client.post(
            f"{ADMIN}/{created['id']}/archive",
            headers=admin_headers,
            json={"expected_version": 2, "reason": "Retire the survey"},
        )
        assert archive.status_code == 200, archive.text
        archived = archive.json()
        assert archived["status"] == "archived"
        assert archived["archived_at"] is not None
        assert archived["version"] == 3

        stale_archive = await client.post(
            f"{ADMIN}/{created['id']}/archive",
            headers=admin_headers,
            json={"expected_version": 2, "reason": "Duplicate archive"},
        )
        assert stale_archive.status_code == 409
        edit_archived = await client.patch(
            f"{ADMIN}/{created['id']}",
            headers=admin_headers,
            json={
                "expected_version": 3,
                "reason": "Try to edit archived",
                "name": "No",
            },
        )
        assert edit_archived.status_code == 409

        archive_rows = (
            await db_session.execute(
                select(models.AdminAuditLog)
                .where(
                    models.AdminAuditLog.target_id == created["id"],
                    models.AdminAuditLog.action == "admin.survey.archive",
                )
            )
        ).scalars().all()
        assert len(archive_rows) == 1
        assert archive_rows[0].after_state["status"] == "archived"

        listed = await client.get(ADMIN, headers=admin_headers)
        assert listed.status_code == 200
        body = listed.json()
        assert body["catalog"]["minimum_sample"] == 5
        assert any(row["id"] == created["id"] for row in body["surveys"])
        assert "feature_keys" in body["catalog"]


class TestEligibilityAndResponses:
    async def test_requires_auth_and_targets_effective_plan_and_features(
        self, client: AsyncClient, survey_seed: SurveySeed, monkeypatch
    ) -> None:
        assert (await client.get(ELIGIBLE)).status_code == 401
        _admin_id, admin_headers = await survey_seed.admin_headers()
        free_id, free_headers = await survey_seed.user_headers(plan="free")
        pro_id, pro_headers = await survey_seed.user_headers(plan="pro")

        pro_only = await survey_seed.create(
            client,
            admin_headers,
            key=f"test_survey_pro_{uuid.uuid4().hex[:8]}",
            target_plan_families=["pro"],
        )
        feature_only = await survey_seed.create(
            client,
            admin_headers,
            key=f"test_survey_feat_{uuid.uuid4().hex[:8]}",
            target_feature_keys=["compile"],
        )
        assert (
            await client.post(
                f"/surveys/{pro_only['id']}/responses", json={"score": 9}
            )
        ).status_code == 401
        assert (
            await client.post(f"/surveys/{pro_only['id']}/dismiss")
        ).status_code == 401

        free_body = (await client.get(ELIGIBLE, headers=free_headers)).json()
        free_ids = {row["id"] for row in free_body["surveys"]}
        assert feature_only["id"] in free_ids
        assert pro_only["id"] not in free_ids
        eligible_feature = next(
            row for row in free_body["surveys"] if row["id"] == feature_only["id"]
        )
        assert eligible_feature["score_min"] == 0
        assert eligible_feature["score_max"] == 10

        real_effective = survey_service.entitlement_service.effective_snapshot

        async def fake_effective(user, db=None):
            if user == free_id:
                return {"plan_family": "free", "features": {"compile": False}}
            if user == pro_id:
                return {"plan_family": "pro", "features": {"compile": True}}
            return await real_effective(user, db)

        monkeypatch.setattr(
            survey_service.entitlement_service, "effective_snapshot", fake_effective
        )
        pro_body = (await client.get(ELIGIBLE, headers=pro_headers)).json()
        pro_ids = {row["id"] for row in pro_body["surveys"]}
        assert pro_only["id"] in pro_ids
        assert feature_only["id"] in pro_ids
        free_body_after = (await client.get(ELIGIBLE, headers=free_headers)).json()
        assert feature_only["id"] not in {
            row["id"] for row in free_body_after["surveys"]
        }

    async def test_surface_and_trigger_event_targeting_and_response_validation(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        _user_id, user_headers = await survey_seed.user_headers()
        survey = await survey_seed.create(
            client,
            admin_headers,
            surface="billing",
            trigger_event="compile_completed",
            key=f"test_survey_target_{uuid.uuid4().hex[:8]}",
        )
        app_wide = await survey_seed.create(
            client,
            admin_headers,
            surface="app",
            trigger_event="page_view",
            key=f"test_survey_app_{uuid.uuid4().hex[:8]}",
        )
        wrong_page = (
            await client.get(
                ELIGIBLE,
                headers=user_headers,
                params={"surface": "dashboard", "trigger_event": "page_view"},
            )
        ).json()
        ids = {row["id"] for row in wrong_page["surveys"]}
        assert survey["id"] not in ids
        assert app_wide["id"] in ids
        matching = (
            await client.get(
                ELIGIBLE,
                headers=user_headers,
                params={"surface": "billing", "trigger_event": "compile_completed"},
            )
        ).json()
        matching_ids = {row["id"] for row in matching["surveys"]}
        assert survey["id"] in matching_ids
        assert app_wide["id"] not in matching_ids
        wrong_trigger = (
            await client.get(
                ELIGIBLE,
                headers=user_headers,
                params={"surface": "billing", "trigger_event": "page_view"},
            )
        ).json()
        wrong_trigger_ids = {row["id"] for row in wrong_trigger["surveys"]}
        assert survey["id"] not in wrong_trigger_ids
        assert app_wide["id"] in wrong_trigger_ids

        session_id = _id("test-survey-sess")
        await survey_seed.consent(session_id=session_id, decision="granted")
        bad_surface = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={
                "score": 9,
                "surface": "dashboard",
                "trigger_event": "compile_completed",
                "consent_session_id": session_id,
            },
        )
        assert bad_surface.status_code == 403
        bad_trigger = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={
                "score": 9,
                "surface": "billing",
                "trigger_event": "page_view",
                "consent_session_id": session_id,
            },
        )
        assert bad_trigger.status_code == 403
        good = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={
                "score": 9,
                "surface": "billing",
                "trigger_event": "compile_completed",
                "consent_session_id": session_id,
            },
        )
        assert good.status_code == 201, good.text

    async def test_consent_rejection_granted_write_and_unique_duplicate(
        self, client: AsyncClient, survey_seed: SurveySeed, db_session: AsyncSession
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        user_id, user_headers = await survey_seed.user_headers()
        survey = await survey_seed.create(client, admin_headers)
        anonymous_id = _id("test-survey-anon")
        session_id = _id("test-survey-sess")

        no_consent = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={"score": 9, "consent_anonymous_id": anonymous_id},
        )
        assert no_consent.status_code == 403
        assert "consent" in no_consent.json()["detail"].lower()

        await survey_seed.consent(anonymous_id=anonymous_id, decision="denied")
        denied = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={"score": 9, "consent_anonymous_id": anonymous_id},
        )
        assert denied.status_code == 403

        await survey_seed.consent(
            anonymous_id=anonymous_id,
            decision="withdrawn",
            created_at=NOW - timedelta(minutes=1),
        )
        withdrawn = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={"score": 9, "consent_anonymous_id": anonymous_id},
        )
        assert withdrawn.status_code == 403

        await survey_seed.consent(
            session_id=session_id,
            decision="granted",
            created_at=NOW - timedelta(seconds=10),
        )
        accepted = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={
                "survey_key": survey["key"],
                "score": 9,
                "surface": "dashboard",
                "trigger_event": "page_view",
                "consent_anonymous_id": anonymous_id,
                "consent_session_id": session_id,
            },
        )
        assert accepted.status_code == 201, accepted.text
        body = accepted.json()
        assert body["accepted"] is True
        assert body["score"] == 9
        assert "respondent_key" not in body

        row = (
            await db_session.execute(
                select(models.SurveyResponse).where(
                    models.SurveyResponse.survey_id == survey["id"]
                )
            )
        ).scalar_one()
        assert len(row.respondent_key) == 64
        assert row.respondent_key != user_id
        assert row.respondent_key == survey_service.respondent_key_for_user(user_id)
        assert row.consent_evidence == "session_id"
        assert row.plan_family == "free"
        assert row.feature_key is None
        assert row.consent_verified_at is not None
        assert "anonymous_id" not in models.SurveyResponse.__table__.c
        assert "session_id" not in models.SurveyResponse.__table__.c

        duplicate = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={"score": 8, "consent_session_id": session_id},
        )
        assert duplicate.status_code == 409, duplicate.text

    async def test_score_range_validation_and_extra_fields(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        _user_id, user_headers = await survey_seed.user_headers()
        nps = await survey_seed.create(client, admin_headers)
        csat = await survey_seed.create(
            client, admin_headers, kind="csat", prompt="How satisfied are you?"
        )
        session_id = _id("test-survey-sess")
        await survey_seed.consent(session_id=session_id, decision="granted")

        assert (
            await client.post(
                f"/surveys/{nps['id']}/responses",
                headers=user_headers,
                json={"score": 11, "consent_session_id": session_id},
            )
        ).status_code == 422
        assert (
            await client.post(
                f"/surveys/{nps['id']}/responses",
                headers=user_headers,
                json={"score": -1, "consent_session_id": session_id},
            )
        ).status_code == 422
        assert (
            await client.post(
                f"/surveys/{nps['id']}/responses",
                headers=user_headers,
                json={"score": 9, "consent_session_id": session_id, "comment": "hello"},
            )
        ).status_code == 422
        assert (
            await client.post(
                f"/surveys/{csat['id']}/responses",
                headers=user_headers,
                json={"score": 0, "consent_session_id": session_id},
            )
        ).status_code == 422
        assert (
            await client.post(
                f"/surveys/{csat['id']}/responses",
                headers=user_headers,
                json={"score": 6, "consent_session_id": session_id},
            )
        ).status_code == 422
        ok = await client.post(
            f"/surveys/{csat['id']}/responses",
            headers=user_headers,
            json={"score": 5, "consent_session_id": session_id},
        )
        assert ok.status_code == 201, ok.text

    async def test_dismissal_cooldown_resurface_and_idempotency(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        _user_id, user_headers = await survey_seed.user_headers()
        survey = await survey_seed.create(client, admin_headers, cooldown_days=30)

        before = (await client.get(ELIGIBLE, headers=user_headers)).json()
        assert survey["id"] in {row["id"] for row in before["surveys"]}

        dismissed = await client.post(
            f"/surveys/{survey['id']}/dismiss", headers=user_headers
        )
        assert dismissed.status_code == 200, dismissed.text
        body = dismissed.json()
        assert body["dismissed"] is True
        assert body["snoozed_until"] is not None
        hidden = (await client.get(ELIGIBLE, headers=user_headers)).json()
        assert survey["id"] not in {row["id"] for row in hidden["surveys"]}

        # Second dismiss updates the same pseudonymous row.
        again = await client.post(
            f"/surveys/{survey['id']}/dismiss",
            headers=user_headers,
            json={"snooze_days": 7},
        )
        assert again.status_code == 200
        rows = (
            await survey_seed.db.execute(
                text(
                    "SELECT count(*) FROM survey_dismissals WHERE survey_id = CAST(:sid AS uuid)"
                ),
                {"sid": survey["id"]},
            )
        ).scalar_one()
        assert rows == 1

        # Expire the snooze and verify the survey resurfaces.
        await survey_seed.db.execute(
            text(
                "UPDATE survey_dismissals "
                "SET dismissed_at = now() - interval '2 days', "
                "snoozed_until = now() - interval '1 day' "
                "WHERE survey_id = CAST(:sid AS uuid)"
            ),
            {"sid": survey["id"]},
        )
        await survey_seed.db.commit()
        resurfaced = (await client.get(ELIGIBLE, headers=user_headers)).json()
        assert survey["id"] in {row["id"] for row in resurfaced["surveys"]}

        # cooldown_days=0 is a one-render dismissal: it must not hide forever.
        immediate = await survey_seed.create(
            client,
            admin_headers,
            cooldown_days=0,
            key=f"test_survey_imm_{uuid.uuid4().hex[:8]}",
        )
        dismissed_immediate = await client.post(
            f"/surveys/{immediate['id']}/dismiss", headers=user_headers
        )
        assert dismissed_immediate.status_code == 200
        assert dismissed_immediate.json()["snoozed_until"] is None
        after_zero = (await client.get(ELIGIBLE, headers=user_headers)).json()
        assert immediate["id"] in {row["id"] for row in after_zero["surveys"]}

    async def test_response_and_dismiss_rate_limits_fail_open(
        self, client: AsyncClient, survey_seed: SurveySeed, monkeypatch
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        _user_id, user_headers = await survey_seed.user_headers()
        survey = await survey_seed.create(client, admin_headers)
        session_id = _id("test-survey-sess")
        await survey_seed.consent(session_id=session_id, decision="granted")

        monkeypatch.setattr(survey_service, "RESPONSE_RATE_LIMIT", 2)
        first = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={"score": 9, "consent_session_id": session_id},
        )
        assert first.status_code == 201
        second = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={"score": 9, "consent_session_id": session_id},
        )
        assert second.status_code == 409  # limiter allows request; uniqueness rejects
        third = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={"score": 9, "consent_session_id": session_id},
        )
        assert third.status_code == 429

        monkeypatch.setattr(survey_service, "DISMISS_RATE_LIMIT", 1)
        first_dismiss = await client.post(
            f"/surveys/{survey['id']}/dismiss", headers=user_headers
        )
        assert first_dismiss.status_code == 200
        second_dismiss = await client.post(
            f"/surveys/{survey['id']}/dismiss", headers=user_headers
        )
        assert second_dismiss.status_code == 429

        async def unavailable():
            raise RuntimeError("redis unavailable")

        monkeypatch.setattr(survey_service, "get_redis_client", unavailable)
        assert await survey_service._rate_limit_ok("ratelimit:test", 1, 60) is True

    async def test_eligibility_excludes_archived_and_answered(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        _user_id, user_headers = await survey_seed.user_headers()
        survey = await survey_seed.create(client, admin_headers)
        session_id = _id("test-survey-sess")
        await survey_seed.consent(session_id=session_id, decision="granted")

        answered = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={"score": 10, "consent_session_id": session_id},
        )
        assert answered.status_code == 201
        body = (await client.get(ELIGIBLE, headers=user_headers)).json()
        assert survey["id"] not in {row["id"] for row in body["surveys"]}

        other = await survey_seed.create(
            client, admin_headers, key=f"test_survey_arch_{uuid.uuid4().hex[:8]}"
        )
        archived = await client.post(
            f"{ADMIN}/{other['id']}/archive",
            headers=admin_headers,
            json={"expected_version": 1, "reason": "Archive test survey"},
        )
        assert archived.status_code == 200
        body_after = (await client.get(ELIGIBLE, headers=user_headers)).json()
        assert other["id"] not in {row["id"] for row in body_after["surveys"]}


class TestAdminAnalytics:
    async def test_nps_and_csat_math_breakdowns_trends_and_filters(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        _user_id, user_headers = await survey_seed.user_headers()
        nps = await survey_seed.create(
            client,
            admin_headers,
            key=f"test_survey_nps_{uuid.uuid4().hex[:8]}",
            target_feature_keys=["compile"],
        )
        csat = await survey_seed.create(
            client,
            admin_headers,
            kind="csat",
            prompt="How satisfied are you with Latexy?",
            key=f"test_survey_csat_{uuid.uuid4().hex[:8]}",
        )
        day1 = (NOW - timedelta(days=2)).replace(hour=12, minute=0, second=0, microsecond=0)
        day2 = (NOW - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)

        # NPS: 10 promoters, 5 passives, 5 detractors over 20 -> 50 - 25 = 25.
        nps_scores = [10] * 5 + [9] * 5 + [8] * 3 + [7] * 2 + [6] * 3 + [0] * 2
        for index, score in enumerate(nps_scores):
            await survey_seed.insert_response(
                nps["id"],
                score=score,
                created_at=day1 if index < 10 else day2,
                plan_family="pro" if index < 10 else "free",
                feature_key="compile",
            )
        # CSAT: 5 score-5, 5 score-4, 5 score-2 -> avg 3.67, top-2-box 66.67%.
        csat_scores = [5] * 5 + [4] * 5 + [2] * 5
        for score in csat_scores:
            await survey_seed.insert_response(
                csat["id"],
                score=score,
                created_at=day1,
                plan_family="free",
            )

        body = (
            await client.get(ADMIN_ANALYTICS, headers=admin_headers, params={"days": 30})
        ).json()
        assert body["minimum_sample"] == 5
        assert body["suppressed"] is False
        assert body["suppressed_cells"] == 0
        assert body["total_responses"] == 35
        nps_summary = body["summary"]["nps"]
        assert nps_summary["sample_size"] == 20
        assert nps_summary["promoters"] == 10
        assert nps_summary["passives"] == 5
        assert nps_summary["detractors"] == 5
        assert nps_summary["nps_score"] == 25.0
        assert nps_summary["promoter_pct"] == 50.0
        assert nps_summary["detractor_pct"] == 25.0
        csat_summary = body["summary"]["csat"]
        assert csat_summary["sample_size"] == 15
        assert csat_summary["average_score"] == 3.67
        assert csat_summary["top2_box_pct"] == 66.67
        assert csat_summary["top2_box_count"] == 10

        # Plan breakdown: pro NPS has 10, free NPS has 10 and free CSAT 15.
        plan_rows = {(row["plan_family"], row["kind"]): row for row in body["by_plan"]}
        assert plan_rows[("pro", "nps")]["sample_size"] == 10
        assert plan_rows[("pro", "nps")]["nps_score"] == 100.0
        assert plan_rows[("free", "nps")]["sample_size"] == 10
        assert plan_rows[("free", "nps")]["nps_score"] == -50.0
        assert plan_rows[("free", "csat")]["sample_size"] == 15
        feature_rows = {
            (row["feature_key"], row["kind"]): row for row in body["by_feature"]
        }
        assert feature_rows[("compile", "nps")]["sample_size"] == 20
        assert feature_rows[(None, "csat")]["sample_size"] == 15

        # Trends have one row per day/kind with all buckets >=5 on each day.
        assert len(body["trends"]["nps"]) == 2
        assert len(body["trends"]["csat"]) == 1
        assert all(row["sample_size"] == 10 for row in body["trends"]["nps"])

        # Filters: survey, kind, plan, feature.
        nps_only = (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"days": 30, "survey_id": nps["id"]},
            )
        ).json()
        assert nps_only["summary"]["nps"]["sample_size"] == 20
        assert nps_only["summary"]["csat"]["sample_size"] == 0
        csat_only = (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"days": 30, "kind": "csat"},
            )
        ).json()
        assert csat_only["summary"]["nps"]["sample_size"] == 0
        assert csat_only["summary"]["csat"]["sample_size"] == 15
        pro_only = (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"days": 30, "plan_family": "pro"},
            )
        ).json()
        assert pro_only["summary"]["nps"]["sample_size"] == 10
        assert pro_only["summary"]["csat"]["sample_size"] == 0
        feature_only = (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"days": 30, "feature_key": "compile"},
            )
        ).json()
        assert feature_only["summary"]["nps"]["sample_size"] == 20
        assert feature_only["summary"]["csat"]["sample_size"] == 0

        # Admin-only.
        assert (
            await client.get(ADMIN_ANALYTICS, headers=user_headers)
        ).status_code == 403
        assert (await client.get(ADMIN_ANALYTICS)).status_code == 401

    async def test_empty_period_returns_zero_without_suppression(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        body = (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"days": 7},
            )
        ).json()
        assert body["total_responses"] == 0
        assert body["summary"]["nps"]["sample_size"] == 0
        assert body["summary"]["csat"]["sample_size"] == 0
        assert body["suppressed"] is False
        assert body["suppressed_cells"] == 0
        assert body["trends"] == {"nps": [], "csat": []}
        assert body["by_plan"] == []
        assert body["by_feature"] == []

    async def test_below_five_suppresses_all_scores_counts_and_trends(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        survey = await survey_seed.create(client, admin_headers)
        for index, score in enumerate([10, 9, 2]):
            await survey_seed.insert_response(
                survey["id"],
                score=score,
                created_at=NOW - timedelta(days=1),
            )
        body = (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"days": 30},
            )
        ).json()
        assert body["suppressed"] is True
        assert body["total_responses"] is None
        assert body["summary"]["nps"]["sample_size"] is None
        assert body["summary"]["nps"]["promoters"] is None
        assert body["summary"]["nps"]["passives"] is None
        assert body["summary"]["nps"]["detractors"] is None
        assert body["summary"]["nps"]["nps_score"] is None
        assert body["summary"]["nps"]["suppressed"] is True
        assert body["trends"]["nps"][0]["sample_size"] is None
        assert body["trends"]["nps"][0]["nps_score"] is None
        assert body["by_plan"][0]["sample_size"] is None
        assert "sample_size" in body["summary"]["nps"]["suppressed_cells"]

    async def test_complementary_suppression_hides_companion_bucket_and_breakdown(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        survey = await survey_seed.create(client, admin_headers)
        # 8 responses: 6 promoters, 2 passives, 0 detractors. Passives is small,
        # so the visible promoters bucket must also be hidden.
        scores = [10, 10, 9, 9, 9, 9, 8, 7]  # 6 promoters, 2 passives
        for index, score in enumerate(scores):
            await survey_seed.insert_response(
                survey["id"],
                score=score,
                created_at=NOW - timedelta(days=1),
                plan_family="pro" if index == 0 else "free",
            )
        body = (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"days": 30, "kind": "nps"},
            )
        ).json()
        nps = body["summary"]["nps"]
        assert nps["sample_size"] == 8  # total is safe once a companion is hidden
        assert nps["passives"] is None
        assert nps["promoters"] is None
        assert nps["detractors"] == 0
        assert nps["nps_score"] is None
        assert nps["suppressed"] is True
        assert set(["promoters", "passives", "nps_score"]).issubset(
            set(nps["suppressed_cells"])
        )
        # One small plan bucket (pro=1) forces the companion free plan bucket
        # to be hidden too, so subtracting visible plan rows cannot recover it.
        plan_rows = {row["plan_family"]: row for row in body["by_plan"]}
        assert plan_rows["pro"]["sample_size"] is None
        assert plan_rows["free"]["sample_size"] is None
        assert plan_rows["free"]["suppressed"] is True

    async def test_trend_complementary_suppression_and_half_open_window(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        survey = await survey_seed.create(client, admin_headers)
        day1 = (NOW - timedelta(days=2)).replace(hour=12, minute=0, second=0, microsecond=0)
        day2 = (NOW - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        for score in [10] * 6:
            await survey_seed.insert_response(
                survey["id"], score=score, created_at=day1
            )
        for score in [9, 8]:
            await survey_seed.insert_response(
                survey["id"], score=score, created_at=day2
            )
        body = (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"days": 30, "kind": "nps"},
            )
        ).json()
        trend_rows = body["trends"]["nps"]
        assert len(trend_rows) == 2
        assert all(row["sample_size"] is None for row in trend_rows)
        assert all(row["suppressed"] is True for row in trend_rows)

        # Service boundary: half-open [start_at, end_at), days=1 is today UTC.
        # Derive the fixed clock from NOW so the earlier day2 seeds stay outside
        # this one-day window regardless of the calendar date the suite runs on.
        start_of_day = NOW.replace(hour=0, minute=0, second=0, microsecond=0)
        fixed_now = start_of_day.replace(hour=15)
        end_of_day = start_of_day + timedelta(days=1)
        for score in [10, 9, 9, 8, 8]:
            await survey_seed.insert_response(
                survey["id"], score=score, created_at=start_of_day
            )
            await survey_seed.insert_response(
                survey["id"], score=score, created_at=end_of_day
            )
        boundary = await survey_service.admin_summary(
            survey_seed.db, days=1, kind="nps", now=fixed_now
        )
        assert boundary["period"]["start"] == start_of_day.isoformat()
        assert boundary["period"]["end"] == end_of_day.isoformat()
        assert boundary["period"]["half_open"] is True
        assert boundary["total_responses"] == 5
        assert boundary["summary"]["nps"]["sample_size"] == 5

    async def test_small_bucket_sum_never_below_threshold_within_row(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        survey = await survey_seed.create(client, admin_headers)
        # Promoters=1, passives=2, detractors=7: hiding only 1+2 would let
        # total 10 minus visible 7 recover the small buckets.
        for score in [10, 8, 8] + [0] * 7:
            await survey_seed.insert_response(
                survey["id"], score=score, created_at=NOW - timedelta(days=1)
            )
        body = (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"days": 30, "kind": "nps"},
            )
        ).json()
        nps = body["summary"]["nps"]
        assert nps["sample_size"] == 10
        assert nps["promoters"] is None
        assert nps["passives"] is None
        assert nps["detractors"] is None
        assert nps["nps_score"] is None
        assert nps["suppressed"] is True

    async def test_hidden_group_totals_are_complemented_until_safe(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        survey = await survey_seed.create(client, admin_headers)
        for _ in range(10):
            await survey_seed.insert_response(
                survey["id"],
                score=10,
                created_at=NOW - timedelta(days=1),
                plan_family="pro",
            )
        for plan in ("basic", "free"):
            await survey_seed.insert_response(
                survey["id"],
                score=10,
                created_at=NOW - timedelta(days=1),
                plan_family=plan,
            )
        body = (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"days": 30, "kind": "nps"},
            )
        ).json()
        # Hidden groups basic=1 and free=1 sum to 2 (<5), so the visible pro
        # group (10) must also be hidden to keep the withheld sum >=5.
        plan_rows = body["by_plan"]
        assert {row["plan_family"] for row in plan_rows} == {"pro", "basic", "free"}
        assert all(row["suppressed"] is True for row in plan_rows)
        assert all(row["sample_size"] is None for row in plan_rows)
        assert all(row["promoters"] is None for row in plan_rows)
        assert body["total_responses"] == 12

    async def test_breakdown_buckets_hidden_together_when_any_small_bucket(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        survey = await survey_seed.create(client, admin_headers)
        # Plan pro: 10 promoters. Plan basic: 2 promoters + 8 detractors.
        # Overall promoters 12 is visible; if plan rows exposed promoters,
        # subtracting pro's 10 would recover the small basic promoters=2.
        for _ in range(10):
            await survey_seed.insert_response(
                survey["id"],
                score=10,
                created_at=NOW - timedelta(days=1),
                plan_family="pro",
            )
        for score in [10, 10] + [0] * 8:
            await survey_seed.insert_response(
                survey["id"],
                score=score,
                created_at=NOW - timedelta(days=1),
                plan_family="basic",
            )
        body = (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"days": 30, "kind": "nps"},
            )
        ).json()
        assert body["summary"]["nps"]["promoters"] == 12
        plan_rows = body["by_plan"]
        assert {row["plan_family"] for row in plan_rows} == {"pro", "basic"}
        assert all(row["promoters"] is None for row in plan_rows)
        assert all(row["detractors"] is None for row in plan_rows)
        assert all(row["nps_score"] is None for row in plan_rows)
        assert all(row["suppressed"] is True for row in plan_rows)
        assert all(row["sample_size"] == 10 for row in plan_rows)

    async def test_invalid_filters_rejected(
        self, client: AsyncClient, survey_seed: SurveySeed
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        assert (
            await client.get(
                ADMIN_ANALYTICS, headers=admin_headers, params={"days": 0}
            )
        ).status_code == 422
        assert (
            await client.get(
                ADMIN_ANALYTICS, headers=admin_headers, params={"days": 366}
            )
        ).status_code == 422
        assert (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"plan_family": "enterprise"},
            )
        ).status_code == 422
        assert (
            await client.get(
                ADMIN_ANALYTICS,
                headers=admin_headers,
                params={"feature_key": "not_a_feature"},
            )
        ).status_code == 422


class TestPrivacyAndMigration:
    async def test_tables_have_no_direct_identifiers_or_free_text_columns(
        self, survey_seed: SurveySeed, db_session: AsyncSession
    ) -> None:
        result = (
            await db_session.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_name IN ('survey_definitions', 'survey_responses', "
                    "'survey_dismissals')"
                )
            )
        ).all()
        assert result
        by_table: dict[str, set[str]] = {}
        for table, column in result:
            by_table.setdefault(table, set()).add(column)
        assert "user_id" not in by_table["survey_responses"]
        assert by_table["survey_responses"].isdisjoint(FORBIDDEN_RESPONSE_COLUMNS)
        assert "comment" not in by_table["survey_definitions"]
        assert "respondent_key" in by_table["survey_responses"]
        assert "consent_evidence" in by_table["survey_responses"]
        assert "consent_verified_at" in by_table["survey_responses"]

    async def test_respondent_hmac_is_domain_separated_and_pseudonymous(
        self, client: AsyncClient, survey_seed: SurveySeed, db_session: AsyncSession
    ) -> None:
        _admin_id, admin_headers = await survey_seed.admin_headers()
        user_id, user_headers = await survey_seed.user_headers()
        survey = await survey_seed.create(client, admin_headers)
        session_id = _id("test-survey-sess")
        await survey_seed.consent(session_id=session_id, decision="granted")
        response = await client.post(
            f"/surveys/{survey['id']}/responses",
            headers=user_headers,
            json={"score": 9, "consent_session_id": session_id},
        )
        assert response.status_code == 201

        key_one = survey_service.respondent_key_for_user(user_id)
        key_two = survey_service.respondent_key_for_user(str(uuid.uuid4()))
        assert key_one == survey_service.respondent_key_for_user(user_id)
        assert key_one != key_two
        assert user_id not in key_one
        assert len(key_one) == 64
        assert "pseudonymous" in survey_service.__doc__.lower()
        assert "pseudonymous" in Path(
            survey_service.__file__
        ).read_text(encoding="utf-8").lower()

        # Deleting the account removes direct auth/account rows; the survey row
        # remains aggregate-only pseudonymous data with no FK to the user.
        await db_session.execute(
            text(
                "DELETE FROM usage_analytics WHERE event_metadata->>'event_id' LIKE 'test-survey-%'"
            )
        )
        await db_session.execute(
            text('DELETE FROM session WHERE "userId" = :uid'), {"uid": user_id}
        )
        await db_session.execute(
            text("DELETE FROM users WHERE id = CAST(:uid AS uuid)"), {"uid": user_id}
        )
        await db_session.commit()
        survey_seed.user_ids = [uid for uid in survey_seed.user_ids if uid != user_id]
        remaining = (
            await db_session.execute(
                select(models.SurveyResponse).where(
                    models.SurveyResponse.survey_id == survey["id"]
                )
            )
        ).scalars().all()
        assert len(remaining) == 1
        assert remaining[0].respondent_key == key_one

    def test_migration_shape_and_revision_chain(self) -> None:
        path = (
            Path(__file__).parents[1]
            / "alembic"
            / "versions"
            / "0118_in_app_surveys.py"
        )
        spec = importlib.util.spec_from_file_location("survey_migration", path)
        assert spec and spec.loader
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        assert migration.revision == "0118_in_app_surveys"
        assert migration.down_revision == "0117_payment_billing_country"
        source = path.read_text(encoding="utf-8")
        for fragment in (
            '"survey_definitions"',
            '"survey_responses"',
            '"survey_dismissals"',
            "ck_survey_definitions_kind",
            "ck_survey_definitions_status",
            "ck_survey_definitions_plan_targets",
            "ck_survey_definitions_feature_targets",
            "ck_survey_responses_score",
            "ck_survey_responses_respondent_key",
            "uq_survey_responses_survey_respondent",
            "uq_survey_dismissals_survey_respondent",
            'ondelete="CASCADE"',
            'ondelete="SET NULL"',
        ):
            assert fragment in source
        response_table_source = source.split(
            'op.create_table(\n        "survey_responses"'
        )[1].split('op.create_table(\n        "survey_dismissals"')[0]
        assert 'sa.Column("comment"' not in response_table_source
        assert "ck_survey_responses_consent_evidence" in source
        assert "consent_verified_at" in source

    def test_models_declare_expected_constraints(self) -> None:
        definition_checks = {
            constraint.name
            for constraint in models.SurveyDefinition.__table__.constraints
            if constraint.name
        }
        response_checks = {
            constraint.name
            for constraint in models.SurveyResponse.__table__.constraints
            if constraint.name
        }
        dismissal_checks = {
            constraint.name
            for constraint in models.SurveyDismissal.__table__.constraints
            if constraint.name
        }
        assert "ck_survey_definitions_kind" in definition_checks
        assert "ck_survey_definitions_status" in definition_checks
        assert "ck_survey_definitions_plan_targets" in definition_checks
        assert "ck_survey_definitions_feature_targets" in definition_checks
        assert "ck_survey_responses_score" in response_checks
        assert "ck_survey_responses_respondent_key" in response_checks
        assert "uq_survey_responses_survey_respondent" in response_checks
        assert "uq_survey_dismissals_survey_respondent" in dismissal_checks
        fk = next(iter(models.SurveyResponse.__table__.c.survey_id.foreign_keys))
        assert fk.ondelete == "CASCADE"
        created_by_fk = next(
            iter(models.SurveyDefinition.__table__.c.created_by.foreign_keys)
        )
        assert created_by_fk.ondelete == "SET NULL"
