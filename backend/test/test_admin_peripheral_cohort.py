"""Peripheral admin dashboards share the internal/test cohort exclusion (#2304)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.admin_ats_score_service as ats_service_module
import app.services.admin_career_adoption_service as career_adoption_module
import app.services.admin_document_complexity_service as document_complexity_module
import app.services.admin_feature_adoption_service as feature_adoption_module
import app.services.admin_optimization_acceptance_service as acceptance_module
import app.services.admin_referral_analytics_service as referral_module
import app.services.admin_team_seat_service as team_seat_module
import app.services.editor_mode_analytics_service as editor_mode_module
import app.services.integration_analytics_service as integration_module
import app.services.onboarding_analytics_service as onboarding_module
import app.services.path_analysis_service as path_analysis_module
from app.services.admin_ai_credential_mix_service import credential_mix_snapshot
from app.services.admin_privacy_breakdown_service import admin_privacy_breakdown_service
from app.services.admin_referral_analytics_service import admin_referral_analytics_service
from app.services.admin_team_seat_service import admin_team_seat_service
from app.services.coupon_student_analytics_service import coupon_student_performance
from app.services.dunning_history_service import dunning_recovery_analytics
from app.services.path_analysis_service import admin_path_analysis_service
from app.services.share_portfolio_analytics_service import (
    aggregate as share_portfolio_aggregate,
)
from app.services.share_portfolio_analytics_service import (
    portfolio_breakdown,
    resume_breakdown,
)
from app.services.traffic_source_service import aggregate as traffic_aggregate

PREFIX = "test_peripheral_cohort"
NOW = datetime.now(timezone.utc)
OLD_DAY = datetime(2020, 6, 1, tzinfo=timezone.utc)


def _email() -> str:
    return f"{PREFIX}_{uuid.uuid4().hex}@example.com"


async def _user(
    db: AsyncSession,
    *,
    is_test_account: bool,
    plan: str = "pro",
    created_at: datetime | None = None,
    role: str = "user",
) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, created_at, is_test_account) "
            "VALUES (:id, :email, 'Peripheral Cohort User', :role, true, :plan, 'active', "
            "false, :created, :is_test)"
        ),
        {
            "id": user_id,
            "email": _email(),
            "role": role,
            "plan": plan,
            "created": created_at or NOW,
            "is_test": is_test_account,
        },
    )
    await db.commit()
    return user_id


async def _event(
    db: AsyncSession,
    *,
    user_id: str,
    action: str,
    is_test_event: bool,
    created_at: datetime | None = None,
    metadata: dict[str, Any] | None = None,
    resource_type: str = "feature",
) -> None:
    await db.execute(
        text(
            "INSERT INTO usage_analytics "
            "(id, user_id, action, resource_type, event_metadata, is_test_event, created_at) "
            "VALUES (:id, :uid, :action, :resource, CAST(:metadata AS jsonb), :is_test, :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "action": action,
            "resource": resource_type,
            "metadata": json.dumps(metadata or {}),
            "is_test": is_test_event,
            "created": created_at or NOW,
        },
    )
    await db.commit()


async def _cleanup(db: AsyncSession, user_ids: list[str]) -> None:
    if not user_ids:
        return
    try:
        await db.rollback()
    except Exception:
        pass
    ids = {"ids": user_ids}
    statements = (
        "DELETE FROM referral_rewards WHERE referrer_user_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM referral_attributions WHERE referrer_user_id = ANY(CAST(:ids AS uuid[])) "
        "OR referred_user_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM referral_identities WHERE user_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM coupon_redemptions WHERE user_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM team_seats WHERE owner_user_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM subscription_status_history WHERE user_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM subscription_history WHERE user_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM resume_suggestion_decisions WHERE decided_by_user_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM resumes WHERE user_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM compilations WHERE user_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM optimizations WHERE user_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM usage_analytics WHERE user_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM subscriptions WHERE user_id = ANY(CAST(:ids AS uuid[]))",
        'DELETE FROM session WHERE "userId" = ANY(CAST(:ids AS text[]))',
        "DELETE FROM users WHERE id = ANY(CAST(:ids AS uuid[]))",
    )
    for statement in statements:
        await db.execute(text(statement), ids)
    await db.commit()


async def _admin_headers(db: AsyncSession) -> tuple[dict[str, str], str]:
    user_id = await _user(db, is_test_account=False, role="admin")
    token = f"test_sess_peripheral_{uuid.uuid4().hex}"
    await db.execute(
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
    await db.commit()
    return {"Authorization": f"Bearer {token}"}, user_id


async def _resume(db: AsyncSession, *, user_id: str) -> str:
    resume_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO resumes (id, user_id, title, latex_content, metadata, created_at) "
            "VALUES (:id, :uid, 'Peripheral Cohort Resume', 'x', '{}'::jsonb, :created)"
        ),
        {"id": resume_id, "uid": user_id, "created": NOW - timedelta(days=1)},
    )
    await db.commit()
    return resume_id


async def _seed_optimization(
    db: AsyncSession,
    *,
    user_id: str,
    created_at: datetime,
    model: str,
    industry: str | None = "tech_saas",
    before: float | None = 70,
    after: float | None = 80,
    tokens: int = 1000,
) -> None:
    resume_id = await _resume(db, user_id=user_id)
    await db.execute(
        text(
            "INSERT INTO optimizations "
            "(id, user_id, resume_id, job_description, original_latex, optimized_latex, "
            "provider, model, tokens_used, ats_score, ats_score_before, ats_score_after, "
            "industry, profile, changes_made, is_auto_save, is_checkpoint, created_at) "
            "VALUES (:id, :uid, :resume, 'jd', 'x', 'y', 'openai', :model, :tokens, "
            ":after, :before, :after, :industry, 'startup', '[]'::jsonb, false, false, :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "resume": resume_id,
            "model": model,
            "tokens": tokens,
            "before": before,
            "after": after,
            "industry": industry,
            "created": created_at,
        },
    )
    await db.commit()


async def _seed_compilation(
    db: AsyncSession,
    *,
    user_id: str,
    plan_family: str,
    created_at: datetime,
) -> None:
    await db.execute(
        text(
            "INSERT INTO compilations "
            "(id, user_id, job_id, status, plan_family, compiler, page_count, "
            "section_count, compilation_time, created_at) "
            "VALUES (:id, :uid, :job, 'completed', :plan, 'pdflatex', 2, 3, 900, :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "job": f"test_peripheral_job_{uuid.uuid4().hex}",
            "plan": plan_family,
            "created": created_at,
        },
    )
    await db.commit()


@pytest.mark.asyncio
async def test_referral_summary_excludes_internal_referred_accounts(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(referral_module, "MIN_REFERRAL_USERS", 1)
    user_ids: list[str] = []
    try:
        real_referrer = await _user(db_session, is_test_account=False)
        test_referrer = await _user(db_session, is_test_account=True)
        real_referred = await _user(db_session, is_test_account=False)
        test_referred = await _user(db_session, is_test_account=True)
        user_ids.extend([real_referrer, test_referrer, real_referred, test_referred])

        for referrer, referred in (
            (real_referrer, real_referred),
            (test_referrer, test_referred),
        ):
            identity_id = str(uuid.uuid4())
            await db_session.execute(
                text(
                    "INSERT INTO referral_identities "
                    "(id, user_id, code, code_digest, created_at) "
                    "VALUES (:id, :uid, :code, :digest, :created)"
                ),
                {
                    "id": identity_id,
                    "uid": referrer,
                    "code": uuid.uuid4().hex.upper(),
                    "digest": uuid.uuid4().hex,
                    "created": OLD_DAY,
                },
            )
            await db_session.execute(
                text(
                    "INSERT INTO referral_attributions "
                    "(id, referral_identity_id, referrer_user_id, referred_user_id, "
                    "status, captured_at) "
                    "VALUES (:id, :identity, :referrer, :referred, 'captured', :captured)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "identity": identity_id,
                    "referrer": referrer,
                    "referred": referred,
                    "captured": OLD_DAY,
                },
            )
        await db_session.commit()

        default = await admin_referral_analytics_service.summary(
            db_session, start_date=OLD_DAY.date(), end_date=OLD_DAY.date()
        )
        included = await admin_referral_analytics_service.summary(
            db_session,
            start_date=OLD_DAY.date(),
            end_date=OLD_DAY.date(),
            include_internal=True,
        )

        assert default["funnel"]["captured"] == 1
        assert included["funnel"]["captured"] == 2
        assert default["cohort"]["include_test_accounts"] is False
        assert included["cohort"]["include_test_accounts"] is True
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_coupon_student_performance_excludes_internal_events(
    db_session: AsyncSession,
) -> None:
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False)
        test_user = await _user(db_session, is_test_account=True)
        user_ids.extend([real_user, test_user])
        start = OLD_DAY
        end = OLD_DAY + timedelta(days=1)
        await _event(
            db_session,
            user_id=real_user,
            action="coupon_reserved",
            is_test_event=False,
            created_at=start + timedelta(hours=1),
            metadata={"plan": "pro"},
            resource_type="revenue_lifecycle",
        )
        await _event(
            db_session,
            user_id=test_user,
            action="coupon_reserved",
            is_test_event=True,
            created_at=start + timedelta(hours=2),
            metadata={"plan": "pro"},
            resource_type="revenue_lifecycle",
        )

        default = await coupon_student_performance(
            db_session, start=start, end=end
        )
        included = await coupon_student_performance(
            db_session, start=start, end=end, include_internal=True
        )

        assert default["coupon"]["totals"]["distinct_users"] == 1
        assert included["coupon"]["totals"]["distinct_users"] == 2
        assert default["cohort"]["include_test_accounts"] is False
        assert included["cohort"]["include_test_accounts"] is True
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_career_adoption_excludes_internal_users_and_events(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(career_adoption_module, "MIN_SEGMENT_SIZE", 1)
    plan = f"cohort_{uuid.uuid4().hex[:10]}"
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False, plan=plan)
        test_user = await _user(db_session, is_test_account=True, plan=plan)
        user_ids.extend([real_user, test_user])
        await _event(
            db_session,
            user_id=real_user,
            action="cover_letter_generated",
            is_test_event=False,
        )
        await _event(
            db_session,
            user_id=test_user,
            action="cover_letter_generated",
            is_test_event=True,
        )

        default = await career_adoption_module.admin_career_adoption_service.adoption_report(
            db_session, days=1, plan=plan
        )
        included = await career_adoption_module.admin_career_adoption_service.adoption_report(
            db_session, days=1, plan=plan, include_internal=True
        )

        default_feature = next(
            item for item in default["features"] if item["key"] == "cover_letters"
        )
        included_feature = next(
            item for item in included["features"] if item["key"] == "cover_letters"
        )
        assert default_feature["adoption"]["users"] == 1
        assert included_feature["adoption"]["users"] == 2
        assert default["cohort"]["include_test_accounts"] is False
        assert included["cohort"]["include_test_accounts"] is True
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_ats_score_distribution_excludes_internal_runs(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ats_service_module, "MIN_GROUP_USERS", 1)
    plan = f"cohort_{uuid.uuid4().hex[:10]}"
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False, plan=plan)
        test_user = await _user(db_session, is_test_account=True, plan=plan)
        user_ids.extend([real_user, test_user])
        await _seed_optimization(
            db_session, user_id=real_user, created_at=NOW, model="gpt-real"
        )
        await _seed_optimization(
            db_session, user_id=test_user, created_at=NOW, model="gpt-test"
        )

        default = await ats_service_module.admin_ats_score_service.distribution_report(
            db_session, days=1, plan=plan
        )
        included = await ats_service_module.admin_ats_score_service.distribution_report(
            db_session, days=1, plan=plan, include_internal=True
        )

        assert default["totals"]["runs"] == 1
        assert included["totals"]["runs"] == 2
        assert default["cohort"]["include_test_accounts"] is False
        assert included["cohort"]["include_test_accounts"] is True
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_credential_mix_excludes_internal_ai_ledger_rows(
    db_session: AsyncSession,
) -> None:
    model = f"cohort-model-{uuid.uuid4().hex[:10]}"
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False)
        test_user = await _user(db_session, is_test_account=True)
        user_ids.extend([real_user, test_user])
        await _seed_optimization(
            db_session, user_id=real_user, created_at=NOW, model=model
        )
        await _seed_optimization(
            db_session, user_id=test_user, created_at=NOW, model=model
        )

        default = await credential_mix_snapshot(db_session, days=1, model=model)
        included = await credential_mix_snapshot(
            db_session, days=1, model=model, include_internal=True
        )

        assert default["totals"]["calls"] == 1
        assert included["totals"]["calls"] == 2
        assert default["cohort"]["include_test_accounts"] is False
        assert included["cohort"]["include_test_accounts"] is True
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_feature_adoption_excludes_internal_events(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(feature_adoption_module, "MIN_SEGMENT_SIZE", 1)
    plan = f"cohort_{uuid.uuid4().hex[:10]}"
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False, plan=plan)
        test_user = await _user(db_session, is_test_account=True, plan=plan)
        user_ids.extend([real_user, test_user])
        await _event(
            db_session,
            user_id=real_user,
            action="compile",
            is_test_event=False,
        )
        await _event(
            db_session,
            user_id=test_user,
            action="compile",
            is_test_event=True,
        )

        default = await feature_adoption_module.admin_feature_adoption_service.feature_adoption(
            db_session, days=1, plan=plan
        )
        included = await feature_adoption_module.admin_feature_adoption_service.feature_adoption(
            db_session, days=1, plan=plan, include_internal=True
        )

        assert default["reconciliation"]["audience_users"] == 1
        assert included["reconciliation"]["audience_users"] == 2
        assert default["reconciliation"]["matrix_events"] == 1
        assert included["reconciliation"]["matrix_events"] == 2
        assert default["cohort"]["include_test_accounts"] is False
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_editor_modes_exclude_internal_events(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(editor_mode_module, "MIN_GROUP_SIZE", 1)
    plan = f"cohort_{uuid.uuid4().hex[:10]}"
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False, plan=plan)
        test_user = await _user(db_session, is_test_account=True, plan=plan)
        user_ids.extend([real_user, test_user])
        for user_id, is_test in ((real_user, False), (test_user, True)):
            await _event(
                db_session,
                user_id=user_id,
                action="editor_mode_selected",
                is_test_event=is_test,
                metadata={
                    "mode": "source",
                    "route": "builder",
                    "plan": plan,
                    "document_hash": uuid.uuid4().hex * 2,
                    "event_id": uuid.uuid4().hex,
                },
                resource_type="editor",
            )

        default = await editor_mode_module.editor_mode_analytics_service.snapshot(
            db_session, days=1, plan=plan
        )
        included = await editor_mode_module.editor_mode_analytics_service.snapshot(
            db_session, days=1, plan=plan, include_internal=True
        )

        assert default["reconciliation"]["editor_events"] == 1
        assert included["reconciliation"]["editor_events"] == 2
        assert default["cohort"]["include_test_accounts"] is False
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_integration_analytics_excludes_internal_events(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(integration_module, "MIN_GROUP_SIZE", 1)
    plan = f"cohort_{uuid.uuid4().hex[:10]}"
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False, plan=plan)
        test_user = await _user(db_session, is_test_account=True, plan=plan)
        user_ids.extend([real_user, test_user])
        for user_id, is_test in ((real_user, False), (test_user, True)):
            await _event(
                db_session,
                user_id=user_id,
                action="connected",
                is_test_event=is_test,
                metadata={"provider": "github", "plan": plan},
                resource_type="integration",
            )

        default = await integration_module.snapshot(db_session, days=1, plan=plan)
        included = await integration_module.snapshot(
            db_session, days=1, plan=plan, include_internal=True
        )

        assert default["summary"]["connected"] == 1
        assert included["summary"]["connected"] == 2
        assert default["cohort"]["include_test_accounts"] is False
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_document_complexity_excludes_internal_compilations(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(document_complexity_module, "MIN_GROUP_USERS", 1)
    plan = f"cohort_{uuid.uuid4().hex[:10]}"
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False)
        test_user = await _user(db_session, is_test_account=True)
        user_ids.extend([real_user, test_user])
        await _seed_compilation(
            db_session, user_id=real_user, plan_family=plan, created_at=NOW
        )
        await _seed_compilation(
            db_session, user_id=test_user, plan_family=plan, created_at=NOW
        )

        default = await document_complexity_module.document_complexity_snapshot(
            db_session, days=1, plan=plan
        )
        included = await document_complexity_module.document_complexity_snapshot(
            db_session, days=1, plan=plan, include_internal=True
        )

        assert default["totals"]["compilations"] == 1
        assert included["totals"]["compilations"] == 2
        assert default["cohort"]["include_test_accounts"] is False
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_optimization_acceptance_excludes_internal_suggestions(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acceptance_module, "MIN_GROUP_SIZE", 1)
    plan = f"cohort_{uuid.uuid4().hex[:10]}"
    persona = f"persona_{uuid.uuid4().hex[:10]}"
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False, plan=plan)
        test_user = await _user(db_session, is_test_account=True, plan=plan)
        user_ids.extend([real_user, test_user])
        for user_id in (real_user, test_user):
            resume_id = str(uuid.uuid4())
            await db_session.execute(
                text(
                    "INSERT INTO resumes (id, user_id, title, latex_content, metadata, created_at) "
                    "VALUES (:id, :uid, 'Acceptance Resume', 'x', CAST(:metadata AS jsonb), :created)"
                ),
                {
                    "id": resume_id,
                    "uid": user_id,
                    "metadata": json.dumps({"last_persona": persona}),
                    "created": NOW - timedelta(days=1),
                },
            )
            await db_session.execute(
                text(
                    "INSERT INTO resume_suggestion_decisions "
                    "(id, resume_id, suggestion_id, status, decided_by_user_id, decided_by_role, "
                    "expected_content_sha256, result_content, created_at) "
                    "VALUES (:id, :resume, :suggestion, 'accepted', :uid, 'owner', :sha, 'x', :created)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "resume": resume_id,
                    "suggestion": f"suggestion.{uuid.uuid4().hex}",
                    "uid": user_id,
                    "sha": uuid.uuid4().hex,
                    "created": NOW,
                },
            )
        await db_session.commit()

        default = await acceptance_module.admin_optimization_acceptance_service.acceptance_report(
            db_session, days=1, plan=plan, persona=persona
        )
        included = await acceptance_module.admin_optimization_acceptance_service.acceptance_report(
            db_session, days=1, plan=plan, persona=persona, include_internal=True
        )

        assert default["totals"]["candidates_shown"] == 1
        assert included["totals"]["candidates_shown"] == 2
        assert default["cohort"]["include_test_accounts"] is False
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_team_seats_exclude_internal_owners(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(team_seat_module, "MIN_GROUP_SIZE", 1)
    user_ids: list[str] = []
    try:
        real_owner = await _user(db_session, is_test_account=False, plan="team")
        test_owner = await _user(db_session, is_test_account=True, plan="team")
        user_ids.extend([real_owner, test_owner])
        for owner in (real_owner, test_owner):
            await db_session.execute(
                text(
                    "INSERT INTO team_seats "
                    "(id, owner_user_id, member_email, status, invited_at, created_at) "
                    "VALUES (:id, :owner, :email, 'active', :invited, :created)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "owner": owner,
                    "email": f"{PREFIX}_invitee_{uuid.uuid4().hex[:8]}@example.com",
                    "invited": NOW - timedelta(days=2),
                    "created": NOW - timedelta(days=2),
                },
            )
        await db_session.commit()

        default = await admin_team_seat_service.snapshot(db_session, days=1)
        included = await admin_team_seat_service.snapshot(
            db_session, days=1, include_internal=True
        )

        assert included["summary"]["current"]["seats"] - default["summary"]["current"]["seats"] == 1
        assert default["cohort"]["include_test_accounts"] is False
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_traffic_sources_exclude_internal_visitors_and_signups(
    db_session: AsyncSession,
) -> None:
    user_ids: list[str] = []
    try:
        real_user = await _user(
            db_session, is_test_account=False, created_at=OLD_DAY
        )
        test_user = await _user(
            db_session, is_test_account=True, created_at=OLD_DAY
        )
        user_ids.extend([real_user, test_user])
        for user_id, is_test in ((real_user, False), (test_user, True)):
            await _event(
                db_session,
                user_id=user_id,
                action="traffic_landing",
                is_test_event=is_test,
                created_at=OLD_DAY + timedelta(hours=1),
                metadata={
                    "visitor_id": str(uuid.uuid4()),
                    "session_id": str(uuid.uuid4()),
                    "utm_source": "google",
                    "utm_medium": "cpc",
                    "utm_campaign": "launch",
                    "referrer_host": "google.com",
                },
                resource_type="traffic",
            )
            await _event(
                db_session,
                user_id=user_id,
                action="traffic_signup",
                is_test_event=is_test,
                created_at=OLD_DAY + timedelta(hours=2),
                metadata={
                    "utm_source": "google",
                    "utm_medium": "cpc",
                    "utm_campaign": "launch",
                    "referrer_host": "google.com",
                },
                resource_type="traffic",
            )

        default = await traffic_aggregate(
            db_session, days=1, start_date=OLD_DAY.date(), end_date=OLD_DAY.date()
        )
        included = await traffic_aggregate(
            db_session,
            days=1,
            start_date=OLD_DAY.date(),
            end_date=OLD_DAY.date(),
            include_internal=True,
        )

        assert default["totals"]["visitors"] == 1
        assert included["totals"]["visitors"] == 2
        assert default["totals"]["signups"] == 1
        assert included["totals"]["signups"] == 2
        assert default["cohort"]["include_test_accounts"] is False
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_privacy_breakdowns_exclude_internal_sessions_and_signups(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.services.admin_privacy_breakdown_service as privacy_module

    monkeypatch.setattr(privacy_module, "MIN_COHORT_SIZE", 1)
    user_ids: list[str] = []
    try:
        real_user = await _user(
            db_session, is_test_account=False, created_at=OLD_DAY
        )
        test_user = await _user(
            db_session, is_test_account=True, created_at=OLD_DAY
        )
        user_ids.extend([real_user, test_user])
        for user_id, is_test in ((real_user, False), (test_user, True)):
            await _event(
                db_session,
                user_id=user_id,
                action="page_view",
                is_test_event=is_test,
                created_at=OLD_DAY + timedelta(hours=1),
                metadata={"path": "/dashboard"},
            )

        default = await admin_privacy_breakdown_service.snapshot(
            db_session, days=1, start_date=OLD_DAY.date(), end_date=OLD_DAY.date()
        )
        included = await admin_privacy_breakdown_service.snapshot(
            db_session,
            days=1,
            start_date=OLD_DAY.date(),
            end_date=OLD_DAY.date(),
            include_internal=True,
        )

        assert default["summary"]["page_views"] == 1
        assert included["summary"]["page_views"] == 2
        assert default["summary"]["signups"] == 1
        assert included["summary"]["signups"] == 2
        assert default["cohort"]["include_test_accounts"] is False
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_onboarding_analytics_excludes_internal_events(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(onboarding_module, "MIN_COHORT_SIZE", 1)
    user_ids: list[str] = []
    try:
        real_user = await _user(
            db_session, is_test_account=False, created_at=OLD_DAY
        )
        test_user = await _user(
            db_session, is_test_account=True, created_at=OLD_DAY
        )
        user_ids.extend([real_user, test_user])
        for user_id, is_test in ((real_user, False), (test_user, True)):
            await _event(
                db_session,
                user_id=user_id,
                action="onboarding_step_viewed",
                is_test_event=is_test,
                created_at=OLD_DAY + timedelta(hours=1),
                metadata={
                    "step_key": "welcome",
                    "flow_version": "v1",
                },
                resource_type="onboarding",
            )

        default = await onboarding_module.onboarding_analytics_service.snapshot(
            db_session, days=1, start_date=OLD_DAY.date(), end_date=OLD_DAY.date()
        )
        included = await onboarding_module.onboarding_analytics_service.snapshot(
            db_session,
            days=1,
            start_date=OLD_DAY.date(),
            end_date=OLD_DAY.date(),
            include_internal=True,
        )

        assert default["summary"]["accounts"] == 1
        assert included["summary"]["accounts"] == 2
        assert default["cohort"]["include_test_accounts"] is False
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_dunning_recovery_excludes_internal_subscriptions(
    db_session: AsyncSession,
) -> None:
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False)
        test_user = await _user(db_session, is_test_account=True)
        user_ids.extend([real_user, test_user])
        for user_id in (real_user, test_user):
            await db_session.execute(
                text(
                    "INSERT INTO subscriptions "
                    "(id, user_id, provider, plan_id, status, current_period_start, "
                    "current_period_end, created_at, updated_at) "
                    "VALUES (:id, :uid, 'dodo', 'pro', 'past_due', :start, :end, :start, :start)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "uid": user_id,
                    "start": NOW - timedelta(days=5),
                    "end": NOW + timedelta(days=25),
                },
            )
        await db_session.commit()

        default = await dunning_recovery_analytics(db_session, days=30)
        included = await dunning_recovery_analytics(
            db_session, days=30, include_internal=True
        )

        assert included["summary"]["open_now"] - default["summary"]["open_now"] == 1
        assert default["cohort"]["include_test_accounts"] is False
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_path_analysis_excludes_internal_outcomes(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(path_analysis_module, "MIN_GROUP_SIZE", 1)
    user_ids: list[str] = []
    try:
        real_user = await _user(
            db_session, is_test_account=False, created_at=OLD_DAY - timedelta(days=40)
        )
        test_user = await _user(
            db_session, is_test_account=True, created_at=OLD_DAY - timedelta(days=40)
        )
        user_ids.extend([real_user, test_user])
        for user_id in (real_user, test_user):
            subscription_id = str(uuid.uuid4())
            await db_session.execute(
                text(
                    "INSERT INTO subscriptions "
                    "(id, user_id, provider, plan_id, status, created_at, updated_at) "
                    "VALUES (:id, :uid, 'dodo', 'pro', 'active', :created, :created)"
                ),
                {
                    "id": subscription_id,
                    "uid": user_id,
                    "created": OLD_DAY - timedelta(days=1),
                },
            )
            await db_session.execute(
                text(
                    "INSERT INTO subscription_history "
                    "(id, user_id, subscription_id, plan_id, status, event_type, "
                    "reason, source, effective_at) "
                    "VALUES (:id, :uid, :sid, 'pro', 'active', 'subscription_created', "
                    "'payment_succeeded', 'billing', :effective)"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "uid": user_id,
                    "sid": subscription_id,
                    "effective": OLD_DAY,
                },
            )
        await db_session.commit()

        default = await admin_path_analysis_service.snapshot(
            db_session, days=1, start_date=OLD_DAY.date(), end_date=OLD_DAY.date()
        )
        included = await admin_path_analysis_service.snapshot(
            db_session,
            days=1,
            start_date=OLD_DAY.date(),
            end_date=OLD_DAY.date(),
            include_internal=True,
        )

        assert default["summary"]["outcomes"] == 1
        assert included["summary"]["outcomes"] == 2
        assert default["cohort"]["include_test_accounts"] is False
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_share_portfolio_excludes_internal_owners(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.services.share_portfolio_analytics_service as share_module

    monkeypatch.setattr(share_module, "MIN_COHORT_SIZE", 1)
    plan = f"cohort_{uuid.uuid4().hex[:10]}"
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False, plan=plan)
        test_user = await _user(db_session, is_test_account=True, plan=plan)
        user_ids.extend([real_user, test_user])
        for user_id in (real_user, test_user):
            await db_session.execute(
                text(
                    "UPDATE users SET public_username = :username, portfolio_enabled = true "
                    "WHERE id = :id"
                ),
                {
                    "username": f"cohort_{uuid.uuid4().hex[:10]}",
                    "id": user_id,
                },
            )
            await _event(
                db_session,
                user_id=user_id,
                action="portfolio_view",
                is_test_event=user_id == test_user,
                metadata={
                    "visitor_id": str(uuid.uuid4()),
                    "country": "US",
                    "referrer_host": "google.com",
                },
                resource_type="portfolio",
            )
        await db_session.commit()

        default = await share_portfolio_aggregate(
            db_session, days=1, plan=plan
        )
        included = await share_portfolio_aggregate(
            db_session, days=1, plan=plan, include_internal=True
        )

        assert default["portfolio"]["summary"]["views"] == 1
        assert included["portfolio"]["summary"]["views"] == 2
        assert default["cohort"]["include_test_accounts"] is False
        assert included["cohort"]["include_test_accounts"] is True
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_share_portfolio_breakdowns_accept_the_toggle(
    db_session: AsyncSession,
) -> None:
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False)
        test_user = await _user(db_session, is_test_account=True)
        user_ids.extend([real_user, test_user])
        default = await resume_breakdown(
            db_session, resume_id=str(uuid.uuid4()), days=1
        )
        included = await resume_breakdown(
            db_session,
            resume_id=str(uuid.uuid4()),
            days=1,
            include_internal=True,
        )
        assert default["cohort"]["include_test_accounts"] is False
        assert included["cohort"]["include_test_accounts"] is True
        with pytest.raises(LookupError):
            await portfolio_breakdown(
                db_session, username="missingportfolio", days=1
            )
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_peripheral_routes_expose_the_toggle(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    headers, admin_id = await _admin_headers(db_session)
    user_ids: list[str] = [admin_id]
    try:
        real_user = await _user(db_session, is_test_account=False)
        test_user = await _user(db_session, is_test_account=True)
        user_ids.extend([real_user, test_user])
        await _seed_optimization(
            db_session, user_id=real_user, created_at=NOW, model="gpt-route"
        )
        await _seed_optimization(
            db_session, user_id=test_user, created_at=NOW, model="gpt-route"
        )

        default = await client.get(
            "/admin/analytics/ats-score-distribution?days=1", headers=headers
        )
        included = await client.get(
            "/admin/analytics/ats-score-distribution?days=1&include_internal=true",
            headers=headers,
        )

        assert default.status_code == 200, default.text
        assert included.status_code == 200, included.text
        assert default.json()["cohort"]["include_test_accounts"] is False
        assert included.json()["cohort"]["include_test_accounts"] is True
    finally:
        await _cleanup(db_session, user_ids)
