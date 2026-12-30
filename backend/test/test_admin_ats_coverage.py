"""Admin ATS industry keyword coverage (#2145).

Pure helper tests run without infrastructure (``SKIP_INFRA_CHECK=1``). The
endpoint and writer tests use the shared Postgres test database in CI.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import admin_ats_coverage_service as coverage_module
from app.services.admin_ats_coverage_service import (
    ATS_KEYWORD_COVERAGE_ACTION,
    build_keyword_coverage_metadata,
    count_latex_profile_keyword_hits,
    count_profile_keyword_hits,
    parse_keyword_event_metadata,
    record_ats_score_keyword_coverage,
)
from app.services.industry_ats_profiles import INDUSTRY_PROFILES

SECRET_RESUME = "SECRET_RESUME_CONTENT_2145_MUST_NOT_LEAK"
SECRET_OPTIMIZED = "SECRET_OPTIMIZED_CONTENT_2145_MUST_NOT_LEAK"
SECRET_JD = "SECRET_JOB_DESCRIPTION_2145_MUST_NOT_LEAK"
SECRET_CHANGES = "SECRET_CHANGES_PAYLOAD_2145_MUST_NOT_LEAK"
SECRET_INDUSTRY = "SECRET_INDUSTRY_VALUE_2145_MUST_NOT_ECHO"
SECRET_PROFILE = "SECRET_PROFILE_VALUE_2145_MUST_NOT_ECHO"
SECRET_METADATA_KEY = "SECRET_KEYWORD_METADATA_2145_MUST_NOT_ECHO"
UTC = timezone.utc
ENDPOINT = "/admin/analytics/ats-coverage"
TECH_KEYWORD_COUNT = len(INDUSTRY_PROFILES["tech_saas"]["keywords"])


class TestAtsCoverageHelpers:
    def test_count_profile_keyword_hits_returns_counts_only(self):
        hits, total = count_profile_keyword_hits(
            "Built Python services with Docker and Kubernetes", "tech_saas"
        )
        assert (hits, total) == (3, TECH_KEYWORD_COUNT)
        assert count_profile_keyword_hits("python sql", "technology") == (1, TECH_KEYWORD_COUNT)
        assert count_profile_keyword_hits("python sql", "not_a_profile") == (0, 0)
        assert count_profile_keyword_hits("python sql", "generic") == (0, 0)
        assert count_profile_keyword_hits(None, "tech_saas") == (0, TECH_KEYWORD_COUNT)

    def test_latex_keyword_hits_use_extracted_text_and_shared_matcher(self):
        latex = (
            "\\documentclass{article}\n"
            "\\begin{document}\n"
            "\\textbf{Python} % Kubernetes\n"
            "Docker experience.\n"
            "\\end{document}\n"
        )
        # The raw source still contains the commented keyword; extracted text
        # removes comments so both optimization and ats_score count 2 hits.
        assert count_profile_keyword_hits(latex, "tech_saas")[0] == 3
        assert count_latex_profile_keyword_hits(latex, "tech_saas") == (
            2,
            TECH_KEYWORD_COUNT,
        )
        assert count_latex_profile_keyword_hits(latex, "technology") == (
            2,
            TECH_KEYWORD_COUNT,
        )
        assert count_latex_profile_keyword_hits(None, "tech_saas") == (0, TECH_KEYWORD_COUNT)
        assert count_latex_profile_keyword_hits(latex, "not_a_profile") == (0, 0)

    def test_build_keyword_coverage_metadata_is_allowlisted(self):
        metadata = build_keyword_coverage_metadata(
            industry=SECRET_INDUSTRY,
            profile=SECRET_PROFILE,
            keyword_hits=100,
            keyword_total=20,
            has_job_description=True,
            source="optimization",
        )
        assert metadata is not None
        assert set(metadata) == {
            "industry",
            "profile",
            "keyword_hits",
            "keyword_total",
            "keyword_misses",
            "has_job_description",
            "source",
        }
        assert metadata["industry"] == "unknown"
        assert metadata["profile"] == "unknown"
        assert metadata["keyword_hits"] == 20
        assert metadata["keyword_misses"] == 0
        assert metadata["keyword_total"] == 20
        assert metadata["has_job_description"] is True
        serialized = json.dumps(metadata)
        assert SECRET_INDUSTRY not in serialized
        assert SECRET_PROFILE not in serialized

        legacy = build_keyword_coverage_metadata(
            industry="technology",
            profile="startup",
            keyword_hits=3,
            keyword_total=20,
            has_job_description=None,
            source="ats_score",
        )
        assert legacy is not None
        assert legacy["industry"] == "tech_saas"
        assert legacy["profile"] == "startup"
        assert legacy["has_job_description"] is False
        assert legacy["keyword_misses"] == 17
        assert build_keyword_coverage_metadata(
            industry="tech_saas",
            profile="startup",
            keyword_hits=1,
            keyword_total=2,
            has_job_description=True,
            source="free-form-source",
        ) is None

    def test_parse_keyword_event_metadata_validates_counts(self):
        assert parse_keyword_event_metadata(
            {"keyword_hits": 3, "keyword_misses": 7, "keyword_total": 10}
        ) == (3, 7, 10)
        assert parse_keyword_event_metadata(
            {"keyword_hits": 3, "keyword_total": 10}
        ) == (3, 7, 10)
        assert parse_keyword_event_metadata(
            {"keyword_hits": 12, "keyword_total": 10}
        ) is None
        assert parse_keyword_event_metadata(
            {"keyword_hits": 3, "keyword_misses": 6, "keyword_total": 10}
        ) is None
        assert parse_keyword_event_metadata(
            {"keyword_hits": True, "keyword_total": 10}
        ) is None
        assert parse_keyword_event_metadata({"keyword_hits": -1, "keyword_total": 10}) is None
        assert parse_keyword_event_metadata(None) is None

    def test_service_source_never_reads_job_description_or_keyword_columns(self):
        backend = Path(__file__).resolve().parents[1]
        service = (backend / "app/services/admin_ats_coverage_service.py").read_text(
            encoding="utf-8"
        )
        routes = (backend / "app/api/admin_ats_coverage_routes.py").read_text(encoding="utf-8")
        registered = (backend / "app/api/routes.py").read_text(encoding="utf-8")
        ats_routes = (backend / "app/api/ats_routes.py").read_text(encoding="utf-8")
        resume_routes = (backend / "app/api/resume_routes.py").read_text(encoding="utf-8")

        assert "Optimization.job_description" not in service
        assert "ResumeJobMatch" not in service
        assert "matched_keywords" not in service
        assert "missing_keywords" not in service
        assert "original_latex" not in service
        assert "optimized_latex" not in service
        assert "changes_made" not in service
        assert "require_admin_actor" in routes
        assert "/admin/analytics/ats-coverage" in routes
        assert "admin_ats_coverage_routes import router as admin_ats_coverage_router" in registered
        assert "router.include_router(admin_ats_coverage_router)" in registered
        assert "record_keyword_coverage_event" in ats_routes
        assert "record_keyword_coverage_event" in resume_routes


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
    plan: str = "pro",
    email: str | None = None,
) -> tuple[str, dict[str, str]]:
    user_id = str(uuid.uuid4())
    token = f"test_sess_ats_cov_2145_{uuid.uuid4().hex}"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, 'ATS Coverage User', :role, true, :plan, 'active', false)"
        ),
        {
            "id": user_id,
            "email": email or f"test_ats_cov_{uuid.uuid4().hex[:10]}@example.com",
            "role": role,
            "plan": plan,
        },
    )
    await db.execute(
        text('INSERT INTO session (id, "userId", "expiresAt", token) VALUES (:id, :uid, :exp, :tok)'),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(UTC) + timedelta(days=1),
            "tok": token,
        },
    )
    await db.commit()
    return user_id, {"Authorization": f"Bearer {token}"}


async def _admin_headers(db: AsyncSession) -> dict[str, str]:
    _user_id, headers = await _create_user(db, role="admin")
    return headers


async def _create_resume(db: AsyncSession, *, user_id: str) -> str:
    resume_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO resumes (id, user_id, title, latex_content, metadata, created_at) "
            "VALUES (:id, :uid, 'ATS Coverage Resume', :latex, CAST(:metadata AS jsonb), :created)"
        ),
        {
            "id": resume_id,
            "uid": user_id,
            "latex": SECRET_RESUME,
            "metadata": json.dumps({"last_persona": "startup"}),
            "created": datetime.now(UTC) - timedelta(days=1),
        },
    )
    await db.commit()
    return resume_id


async def _seed_optimization(
    db: AsyncSession,
    *,
    user_id: str,
    resume_id: str,
    after: float | None,
    before: float | None = 50.0,
    industry: str | None = "tech_saas",
    profile: str | None = "startup",
    created_at: datetime | None = None,
    is_auto_save: bool = False,
    is_checkpoint: bool = False,
) -> str:
    optimization_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO optimizations "
            "(id, user_id, resume_id, job_description, original_latex, optimized_latex, "
            "provider, model, ats_score, ats_score_before, ats_score_after, industry, profile, "
            "changes_made, is_auto_save, is_checkpoint, created_at) "
            "VALUES (:id, :uid, :resume, :jd, :original, :optimized, 'openai', 'gpt-4o', "
            ":after, :before, :after, :industry, :profile, CAST(:changes AS jsonb), "
            ":auto_save, :checkpoint, :created)"
        ),
        {
            "id": optimization_id,
            "uid": user_id,
            "resume": resume_id,
            "jd": SECRET_JD,
            "original": SECRET_RESUME,
            "optimized": SECRET_OPTIMIZED,
            "before": before,
            "after": after,
            "industry": industry,
            "profile": profile,
            "changes": json.dumps([{"section": "summary", "reason": SECRET_CHANGES}]),
            "auto_save": is_auto_save,
            "checkpoint": is_checkpoint,
            "created": created_at or (datetime.now(UTC) - timedelta(hours=2)),
        },
    )
    await db.commit()
    return optimization_id


async def _seed_event(
    db: AsyncSession,
    *,
    user_id: str | None,
    industry: str | None = "tech_saas",
    profile: str | None = "startup",
    hits: int = 3,
    misses: int = 17,
    total: int = 20,
    has_job_description: bool = True,
    source: str = "optimization",
    created_at: datetime | None = None,
    extra_metadata: dict | None = None,
) -> None:
    metadata: dict = {
        "industry": industry,
        "profile": profile,
        "keyword_hits": hits,
        "keyword_total": total,
        "keyword_misses": misses,
        "has_job_description": has_job_description,
        "source": source,
    }
    if extra_metadata:
        metadata.update(extra_metadata)
    await db.execute(
        text(
            "INSERT INTO usage_analytics "
            "(id, user_id, action, resource_type, event_metadata, created_at) "
            "VALUES (:id, :uid, :action, 'ats_keyword_coverage', CAST(:metadata AS jsonb), :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "action": ATS_KEYWORD_COVERAGE_ACTION,
            "metadata": json.dumps(metadata),
            "created": created_at or (datetime.now(UTC) - timedelta(hours=1)),
        },
    )
    await db.commit()


async def _seed_analysis_cohort(
    db: AsyncSession,
    *,
    count: int,
    industry: str,
    profile: str = "startup",
    plan: str = "pro",
    score: float = 70.0,
    created_at: datetime | None = None,
) -> list[str]:
    user_ids: list[str] = []
    for _ in range(count):
        user_id, _headers = await _create_user(db, plan=plan)
        resume_id = await _create_resume(db, user_id=user_id)
        await _seed_optimization(
            db,
            user_id=user_id,
            resume_id=resume_id,
            before=score - 10.0,
            after=score,
            industry=industry,
            profile=profile,
            created_at=created_at,
        )
        user_ids.append(user_id)
    return user_ids


async def _seed_keyword_cohort(
    db: AsyncSession,
    *,
    user_ids: list[str],
    industry: str = "tech_saas",
    profile: str = "startup",
    hits: int = 4,
    total: int = 20,
    created_at: datetime | None = None,
    extra_metadata: dict | None = None,
) -> None:
    for user_id in user_ids:
        await _seed_event(
            db,
            user_id=user_id,
            industry=industry,
            profile=profile,
            hits=hits,
            misses=total - hits,
            total=total,
            created_at=created_at,
            extra_metadata=extra_metadata,
        )


class TestAtsCoverageEndpoint:
    @pytest.fixture(autouse=True)
    async def _isolate_coverage(self, db_session: AsyncSession):
        await db_session.execute(text("DELETE FROM optimizations"))
        await db_session.execute(
            text("DELETE FROM usage_analytics WHERE action = :action"),
            {"action": ATS_KEYWORD_COVERAGE_ACTION},
        )
        await db_session.commit()
        yield
        await db_session.execute(text("DELETE FROM optimizations"))
        await db_session.execute(
            text("DELETE FROM usage_analytics WHERE action = :action"),
            {"action": ATS_KEYWORD_COVERAGE_ACTION},
        )
        await db_session.commit()

    async def test_admin_only_access(self, client: AsyncClient, db_session: AsyncSession):
        _uid, user_headers = await _create_user(db_session)
        assert (await client.get(ENDPOINT, headers=user_headers)).status_code == 403

        _sid, support_headers = await _create_user(db_session, role="support")
        assert (await client.get(ENDPOINT, headers=support_headers)).status_code == 403
        assert (await client.get(ENDPOINT)).status_code == 401

        admin = await _admin_headers(db_session)
        allowed = await client.get(ENDPOINT, headers=admin)
        assert allowed.status_code == 200, allowed.text
        payload = allowed.json()
        assert payload["privacy"]["aggregate_only"] is True
        assert payload["privacy"]["per_user_rows"] is False
        assert payload["minimum_users"] == 5

    async def test_zero_usage_catalog_is_visible(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        response = await client.get(ENDPOINT, headers=headers)
        assert response.status_code == 200, response.text
        payload = response.json()
        catalog = {row["key"]: row for row in payload["catalog"]}
        assert set(catalog) == set(INDUSTRY_PROFILES)
        assert len(catalog) == 5
        assert catalog["tech_saas"]["keyword_count"] == TECH_KEYWORD_COUNT
        assert catalog["tech_saas"]["supported"] is True
        assert catalog["generic"]["keyword_count"] == 0
        assert catalog["generic"]["total_weight"] == 0
        assert payload["totals"]["analyses"] == 0
        assert payload["totals"]["distinct_users"] == 0
        assert payload["totals"]["suppressed"] is False
        assert payload["suppressed"] is False
        assert payload["totals"]["keyword_sample_runs"] == 0
        assert payload["totals"]["keyword_hit_rate_pct"] is None
        assert len(payload["totals"]["score_distribution"]) == 10
        assert all(bucket["count"] == 0 for bucket in payload["totals"]["score_distribution"])
        rows = {row["industry"]: row for row in payload["by_industry"]}
        assert set(rows) == set(INDUSTRY_PROFILES)
        assert all(row["coverage_status"] == "no_analyses" for row in rows.values())
        assert all(row["suppressed"] is False for row in rows.values())
        assert payload["reconciliation"]["reconciled"] is True
        assert "date windows" in payload["suppression"]["rule"]
        assert any("date windows" in note for note in payload["notes"])
        assert any(
            "period-window" in risk
            for risk in payload["privacy"]["accepted_residual_risks"]
        )
        assert any("Standalone ATS scoring" in note for note in payload["notes"])

    async def test_totals_keyword_metrics_and_reconciliation(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        users = await _seed_analysis_cohort(db_session, count=5, industry="tech_saas", score=70.0)
        # Add a legacy-alias analysis once: mapped to tech_saas, not a new row.
        resume_id = await _create_resume(db_session, user_id=users[0])
        await _seed_optimization(
            db_session,
            user_id=users[0],
            resume_id=resume_id,
            before=60.0,
            after=70.0,
            industry="technology",
            profile="startup",
        )
        # Invalid score row is excluded and counted.
        bad_user, _headers = await _create_user(db_session)
        bad_resume = await _create_resume(db_session, user_id=bad_user)
        await _seed_optimization(
            db_session,
            user_id=bad_user,
            resume_id=bad_resume,
            before=None,
            after=None,
            industry="tech_saas",
        )
        # Auto-save / checkpoint rows are excluded before scanning.
        await _seed_optimization(
            db_session,
            user_id=users[0],
            resume_id=resume_id,
            after=70.0,
            industry="tech_saas",
            is_auto_save=True,
        )
        await _seed_optimization(
            db_session,
            user_id=users[0],
            resume_id=resume_id,
            after=70.0,
            industry="tech_saas",
            is_checkpoint=True,
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=users,
            industry="tech_saas",
            profile="startup",
            hits=4,
            total=20,
        )
        admin = await _admin_headers(db_session)
        response = await client.get(ENDPOINT, headers=admin)
        assert response.status_code == 200, response.text
        payload = response.json()
        totals = payload["totals"]
        assert totals["analyses"] == 6
        assert totals["distinct_users"] == 5
        assert totals["mean_score"] == 70.0
        assert totals["median_score"] == 70.0
        assert totals["keyword_hits"] == 20
        assert totals["keyword_misses"] == 80
        assert totals["keyword_total"] == 100
        assert totals["keyword_hit_rate_pct"] == 20.0
        assert totals["keyword_sample_runs"] == 5
        assert totals["keyword_sample_users"] == 5
        assert totals["keyword_jd_runs"] == 5
        assert totals["suppressed"] is False
        assert payload["suppressed"] is False
        industry_rows = {row["industry"]: row for row in payload["by_industry"]}
        tech = industry_rows["tech_saas"]
        assert tech["coverage_status"] == "measured"
        assert tech["analyses"] == 6
        assert tech["distinct_users"] == 5
        assert tech["keyword_hits"] == 20
        assert tech["keyword_misses"] == 80
        assert tech["keyword_hit_rate_pct"] == 20.0
        assert tech["keyword_sample_runs"] == 5
        assert tech["suppressed"] is False
        assert industry_rows["healthcare"]["coverage_status"] == "no_analyses"
        profile_rows = {row["profile"]: row for row in payload["by_profile"]}
        assert profile_rows["startup"]["coverage_status"] == "measured"
        assert profile_rows["startup"]["analyses"] == 6
        assert profile_rows["startup"]["keyword_hits"] == 20
        reconciliation = payload["reconciliation"]
        assert reconciliation["rows_scanned"] == 7
        assert reconciliation["included"] == 6
        assert reconciliation["excluded_invalid"] == 1
        assert reconciliation["unknown_industry"] == 0
        assert reconciliation["keyword_events"] == 5
        assert reconciliation["keyword_events_scanned"] == 5
        assert reconciliation["reconciled"] is True
        score_buckets = {bucket["bucket"]: bucket for bucket in tech["score_distribution"]}
        assert score_buckets["70-79"]["count"] == 6

    async def test_unknown_and_legacy_values_never_echo_stored_text(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        users = await _seed_analysis_cohort(
            db_session,
            count=5,
            industry=SECRET_INDUSTRY,
            profile=SECRET_PROFILE,
            score=80.0,
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=users,
            industry=SECRET_INDUSTRY,
            profile=SECRET_PROFILE,
            hits=5,
            total=20,
            extra_metadata={SECRET_METADATA_KEY: SECRET_JD},
        )
        admin = await _admin_headers(db_session)
        response = await client.get(ENDPOINT, headers=admin)
        assert response.status_code == 200, response.text
        body = response.text
        for secret in (
            SECRET_RESUME,
            SECRET_OPTIMIZED,
            SECRET_JD,
            SECRET_CHANGES,
            SECRET_INDUSTRY,
            SECRET_PROFILE,
            SECRET_METADATA_KEY,
        ):
            assert secret not in body
        assert "SECRET_" not in body
        payload = response.json()
        industry_rows = {row["industry"]: row for row in payload["by_industry"]}
        assert "unknown" in industry_rows
        unknown = industry_rows["unknown"]
        assert unknown["label"] == "Unknown / unmapped"
        assert unknown["supported"] is False
        assert unknown["analyses"] == 5
        assert unknown["distinct_users"] == 5
        assert unknown["keyword_hits"] == 25
        assert unknown["keyword_total"] == 100
        assert unknown["coverage_status"] == "measured"
        profile_rows = {row["profile"]: row for row in payload["by_profile"]}
        assert set(profile_rows) == {"unknown"}
        assert profile_rows["unknown"]["analyses"] == 5
        assert payload["reconciliation"]["unknown_industry"] == 5
        assert payload["reconciliation"]["unknown_industry_keyword_events"] == 5
        assert payload["reconciliation"]["reconciled"] is True

        filtered = await client.get(f"{ENDPOINT}?industry=unknown", headers=admin)
        assert filtered.status_code == 200, filtered.text
        filtered_payload = filtered.json()
        assert filtered_payload["filters"]["industry"] == ["unknown"]
        assert {row["industry"] for row in filtered_payload["by_industry"]} == {"unknown"}
        assert filtered_payload["totals"]["analyses"] == 5
        assert filtered_payload["totals"]["keyword_hits"] == 25

    async def test_legacy_alias_maps_to_canonical_industry(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        users = await _seed_analysis_cohort(
            db_session, count=5, industry="technology", profile="startup", score=65.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=users,
            industry="technology",
            profile="startup",
            hits=2,
            total=20,
        )
        admin = await _admin_headers(db_session)
        payload = (await client.get(ENDPOINT, headers=admin)).json()
        industry_rows = {row["industry"]: row for row in payload["by_industry"]}
        assert "technology" not in industry_rows
        assert industry_rows["tech_saas"]["analyses"] == 5
        assert industry_rows["tech_saas"]["keyword_hits"] == 10
        assert industry_rows["tech_saas"]["coverage_status"] == "measured"
        # Profile rows share the same cohort across dimensions and are only
        # published when no cohort is suppressed.
        assert payload["suppression"]["complementary_suppression"] is False

    async def test_small_cohort_suppression_and_no_differencing(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        tech_users = await _seed_analysis_cohort(
            db_session, count=5, industry="tech_saas", profile="startup", score=70.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=tech_users,
            industry="tech_saas",
            profile="startup",
            hits=4,
            total=20,
        )
        small_users = await _seed_analysis_cohort(
            db_session, count=2, industry="healthcare", profile="enterprise", score=60.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=small_users,
            industry="healthcare",
            profile="enterprise",
            hits=8,
            total=20,
        )
        admin = await _admin_headers(db_session)
        payload = (await client.get(ENDPOINT, headers=admin)).json()
        industry_rows = {row["industry"]: row for row in payload["by_industry"]}
        assert industry_rows["tech_saas"]["coverage_status"] == "measured"
        assert industry_rows["tech_saas"]["analyses"] == 5
        healthcare = industry_rows["healthcare"]
        assert healthcare["coverage_status"] == "insufficient_sample"
        assert healthcare["suppressed"] is True
        assert healthcare["analyses"] is None
        assert healthcare["distinct_users"] is None
        assert healthcare["keyword_hits"] is None
        assert "analyses_cohort_below_minimum" in healthcare["suppression_reasons"]
        assert "keyword_cohort_below_minimum" in healthcare["suppression_reasons"]
        # Totals are withheld because a hidden cohort could be recovered by
        # subtracting visible rows from published totals.
        assert payload["suppressed"] is True
        assert payload["totals"]["suppressed"] is True
        assert payload["totals"]["analyses"] is None
        assert payload["totals"]["distinct_users"] is None
        assert payload["totals"]["keyword_hits"] is None
        assert payload["totals"]["score_distribution"] == []
        assert payload["suppression"]["filtered_suppressed"] is False
        assert payload["suppression"]["complementary_suppression"] is True
        assert payload["suppression"]["suppressed_industry_rows"] == 1
        # Numeric reconciliation/excluded counts leak hidden cohort sizes, so
        # every count is withheld while boolean reconciliation metadata stays.
        reconciliation = payload["reconciliation"]
        assert reconciliation["suppressed"] is True
        assert reconciliation["source"] == "optimizations+usage_analytics"
        assert reconciliation["reconciled"] is True
        assert reconciliation["keyword_events_truncated"] is False
        assert payload["excluded"] == {
            "invalid_scores": None,
            "auto_save_rows_excluded": True,
            "unlinked_keyword_events": None,
            "suppressed": True,
        }
        for field in (
            "rows_scanned",
            "included",
            "excluded_invalid",
            "excluded_filtered",
            "unknown_industry",
            "unknown_industry_keyword_events",
            "keyword_events",
            "keyword_events_scanned",
            "keyword_events_unlinked",
            "keyword_events_invalid",
            "keyword_events_filtered",
        ):
            assert reconciliation[field] is None
        # Profile rows overlap with the hidden industry cohort, so they are all
        # withheld too (no cross-dimension differencing).
        profile_rows = {row["profile"]: row for row in payload["by_profile"]}
        assert profile_rows["startup"]["suppressed"] is True
        assert profile_rows["startup"]["analyses"] is None
        assert profile_rows["startup"]["keyword_hits"] is None
        assert "complementary_suppression" in profile_rows["startup"]["suppression_reasons"]
        assert profile_rows["enterprise"]["suppressed"] is True
        assert profile_rows["enterprise"]["analyses"] is None
        assert payload["suppression"]["suppressed_profile_rows"] == 2

        only_small = (
            await client.get(f"{ENDPOINT}?industry=healthcare", headers=admin)
        ).json()
        assert only_small["suppressed"] is True
        assert only_small["suppression"]["filtered_suppressed"] is True
        assert only_small["totals"]["analyses"] is None
        assert only_small["totals"]["distinct_users"] is None
        assert only_small["totals"]["keyword_hits"] is None
        # Small-cohort response must not expose hidden row or event counts.
        assert only_small["reconciliation"]["rows_scanned"] is None
        assert only_small["reconciliation"]["included"] is None
        assert only_small["reconciliation"]["excluded_filtered"] is None
        assert only_small["reconciliation"]["keyword_events"] is None
        assert only_small["reconciliation"]["suppressed"] is True
        assert only_small["reconciliation"]["reconciled"] is True
        assert only_small["excluded"]["invalid_scores"] is None
        assert only_small["excluded"]["unlinked_keyword_events"] is None
        assert only_small["excluded"]["suppressed"] is True
        # Filtered industry requests list only the selected industry row, not
        # the full catalog of zero-usage industries.
        assert {row["industry"] for row in only_small["by_industry"]} == {"healthcare"}
        small_row = {row["industry"]: row for row in only_small["by_industry"]}["healthcare"]
        assert small_row["coverage_status"] == "insufficient_sample"
        assert small_row["suppressed"] is True
        assert small_row["analyses"] is None

    async def test_small_keyword_cohort_with_enough_analyses_is_suppressed(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        users = await _seed_analysis_cohort(
            db_session, count=5, industry="finance_banking", profile="startup", score=75.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=users[:2],
            industry="finance_banking",
            profile="startup",
            hits=3,
            total=19,
        )
        admin = await _admin_headers(db_session)
        payload = (await client.get(ENDPOINT, headers=admin)).json()
        row = {r["industry"]: r for r in payload["by_industry"]}["finance_banking"]
        assert row["coverage_status"] == "insufficient_sample"
        assert row["suppressed"] is True
        assert row["analyses"] is None
        assert row["distinct_users"] is None
        assert row["keyword_hits"] is None
        assert row["keyword_sample_runs"] is None
        assert row["suppression_reasons"] == ["keyword_cohort_below_minimum"]
        assert payload["suppressed"] is True
        assert payload["totals"]["analyses"] is None
        assert payload["totals"]["keyword_hit_rate_pct"] is None
        assert payload["reconciliation"]["rows_scanned"] is None
        assert payload["reconciliation"]["keyword_events_scanned"] is None
        assert payload["excluded"]["invalid_scores"] is None
        assert payload["excluded"]["unlinked_keyword_events"] is None

    async def test_historical_analyses_without_events_are_not_instrumented(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        users = await _seed_analysis_cohort(
            db_session, count=5, industry="consulting", profile="academic", score=68.0
        )
        assert len(users) == 5
        admin = await _admin_headers(db_session)
        payload = (await client.get(ENDPOINT, headers=admin)).json()
        row = {r["industry"]: r for r in payload["by_industry"]}["consulting"]
        assert row["coverage_status"] == "not_instrumented"
        assert row["suppressed"] is False
        assert row["analyses"] == 5
        assert row["distinct_users"] == 5
        assert row["keyword_hits"] is None
        assert row["keyword_misses"] is None
        assert row["keyword_hit_rate_pct"] is None
        assert row["keyword_sample_runs"] == 0
        assert row["keyword_sample_users"] == 0
        assert payload["suppressed"] is False
        assert payload["totals"]["analyses"] == 5
        assert payload["totals"]["keyword_sample_runs"] == 0
        assert payload["totals"]["keyword_hits"] is None
        profile_row = {r["profile"]: r for r in payload["by_profile"]}["academic"]
        assert profile_row["coverage_status"] == "not_instrumented"
        assert payload["reconciliation"]["keyword_events"] == 0
        assert payload["reconciliation"]["reconciled"] is True

    async def test_period_filter_and_invalid_ranges(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        now = datetime.now(UTC)
        old_at = now - timedelta(days=60)
        recent_users = await _seed_analysis_cohort(
            db_session, count=5, industry="tech_saas", profile="startup", score=70.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=recent_users,
            industry="tech_saas",
            profile="startup",
            hits=2,
            total=20,
            created_at=now - timedelta(hours=1),
        )
        old_users = await _seed_analysis_cohort(
            db_session,
            count=5,
            industry="tech_saas",
            profile="startup",
            score=40.0,
            created_at=old_at,
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=old_users,
            industry="tech_saas",
            profile="startup",
            hits=8,
            total=20,
            created_at=old_at,
        )
        admin = await _admin_headers(db_session)
        default_payload = (await client.get(f"{ENDPOINT}?days=30", headers=admin)).json()
        assert default_payload["totals"]["analyses"] == 5
        assert default_payload["totals"]["mean_score"] == 70.0
        assert default_payload["totals"]["keyword_hits"] == 10
        assert default_payload["totals"]["keyword_hit_rate_pct"] == 10.0
        old_day = old_at.date().isoformat()
        old_payload = (
            await client.get(
                f"{ENDPOINT}?start_date={old_day}&end_date={old_day}",
                headers=admin,
            )
        ).json()
        assert old_payload["date_range"]["days"] == 1
        assert old_payload["totals"]["analyses"] == 5
        assert old_payload["totals"]["mean_score"] == 40.0
        assert old_payload["totals"]["keyword_hits"] == 40
        assert old_payload["totals"]["keyword_hit_rate_pct"] == 40.0

        reversed_range = await client.get(
            f"{ENDPOINT}?start_date=2026-02-02&end_date=2026-02-01", headers=admin
        )
        assert reversed_range.status_code == 422
        bad_date = await client.get(f"{ENDPOINT}?start_date=not-a-date", headers=admin)
        assert bad_date.status_code == 422

    async def test_industry_profile_and_plan_filters(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        tech_users = await _seed_analysis_cohort(
            db_session, count=5, industry="tech_saas", profile="startup", plan="pro", score=70.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=tech_users,
            industry="tech_saas",
            profile="startup",
            hits=4,
            total=20,
        )
        health_users = await _seed_analysis_cohort(
            db_session, count=5, industry="healthcare", profile="enterprise", plan="free", score=60.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=health_users,
            industry="healthcare",
            profile="enterprise",
            hits=6,
            total=18,
        )
        admin = await _admin_headers(db_session)
        payload = (
            await client.get(
                f"{ENDPOINT}?industry=tech_saas&profile=startup&plan=pro", headers=admin
            )
        ).json()
        assert payload["filters"]["industry"] == ["tech_saas"]
        assert payload["filters"]["profile"] == ["startup"]
        assert payload["filters"]["plan"] == ["pro"]
        assert {row["industry"] for row in payload["by_industry"]} == {"tech_saas"}
        assert {row["profile"] for row in payload["by_profile"]} == {"startup"}
        assert payload["totals"]["analyses"] == 5
        assert payload["totals"]["keyword_hits"] == 20
        assert payload["suppression"]["filter_complement_suppression"] is False
        assert payload["reconciliation"]["excluded_filtered"] >= 5
        assert payload["reconciliation"]["keyword_events_filtered"] >= 5

        free_payload = (await client.get(f"{ENDPOINT}?plan=free", headers=admin)).json()
        # The excluded pro complement has 5 distinct users, so differencing
        # resolves to a publishable (not small) cohort and is not suppressed.
        assert free_payload["suppression"]["plan_complement_suppression"] is False
        assert free_payload["totals"]["analyses"] == 5
        assert free_payload["totals"]["keyword_hits"] == 30
        assert {row["industry"] for row in free_payload["by_industry"] if row["analyses"]} == {
            "healthcare"
        }

    async def test_plan_filter_complement_suppression_blocks_differencing(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        pro_users = await _seed_analysis_cohort(
            db_session, count=5, industry="tech_saas", profile="startup", plan="pro", score=70.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=pro_users,
            industry="tech_saas",
            profile="startup",
            hits=4,
            total=20,
        )
        free_users = await _seed_analysis_cohort(
            db_session, count=2, industry="tech_saas", profile="startup", plan="free", score=60.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=free_users,
            industry="tech_saas",
            profile="startup",
            hits=8,
            total=20,
        )
        admin = await _admin_headers(db_session)
        unfiltered = (await client.get(ENDPOINT, headers=admin)).json()
        assert unfiltered["suppressed"] is False
        assert unfiltered["totals"]["analyses"] == 7
        assert unfiltered["reconciliation"]["included"] == 7

        filtered = (await client.get(f"{ENDPOINT}?plan=pro", headers=admin)).json()
        assert filtered["suppressed"] is True
        assert filtered["suppression"]["filter_complement_suppression"] is True
        assert filtered["suppression"]["plan_complement_suppression"] is True
        assert filtered["suppression"]["profile_complement_suppression"] is False
        assert filtered["totals"]["analyses"] is None
        tech_row = {row["industry"]: row for row in filtered["by_industry"]}["tech_saas"]
        assert tech_row["suppressed"] is True
        assert tech_row["analyses"] is None
        assert tech_row["keyword_hits"] is None
        assert "complement_cohort_below_minimum" in tech_row["suppression_reasons"]
        startup_row = {row["profile"]: row for row in filtered["by_profile"]}["startup"]
        assert startup_row["suppressed"] is True
        assert startup_row["analyses"] is None
        assert "complement_cohort_below_minimum" in startup_row["suppression_reasons"]
        assert filtered["reconciliation"]["rows_scanned"] is None
        assert filtered["reconciliation"]["included"] is None
        assert filtered["reconciliation"]["suppressed"] is True
        assert filtered["excluded"]["invalid_scores"] is None
        assert filtered["excluded"]["suppressed"] is True

    async def test_profile_filter_complement_suppression_checks_each_cell(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        startup_tech = await _seed_analysis_cohort(
            db_session, count=5, industry="tech_saas", profile="startup", score=72.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=startup_tech,
            industry="tech_saas",
            profile="startup",
            hits=4,
            total=20,
        )
        enterprise_tech = await _seed_analysis_cohort(
            db_session, count=2, industry="tech_saas", profile="enterprise", score=55.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=enterprise_tech,
            industry="tech_saas",
            profile="enterprise",
            hits=3,
            total=20,
        )
        startup_finance = await _seed_analysis_cohort(
            db_session, count=5, industry="finance_banking", profile="startup", score=68.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=startup_finance,
            industry="finance_banking",
            profile="startup",
            hits=5,
            total=20,
        )
        enterprise_finance = await _seed_analysis_cohort(
            db_session, count=5, industry="finance_banking", profile="enterprise", score=58.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=enterprise_finance,
            industry="finance_banking",
            profile="enterprise",
            hits=2,
            total=20,
        )
        admin = await _admin_headers(db_session)
        unfiltered = (await client.get(ENDPOINT, headers=admin)).json()
        assert unfiltered["suppressed"] is False
        assert unfiltered["totals"]["analyses"] == 17

        filtered = (await client.get(f"{ENDPOINT}?profile=startup", headers=admin)).json()
        # Total complement is 7 users (publishable), but the tech_saas cell's
        # complement is only the 2 enterprise users, so that cell is withheld.
        assert filtered["suppression"]["filter_complement_suppression"] is True
        assert filtered["suppression"]["profile_complement_suppression"] is True
        assert filtered["suppression"]["plan_complement_suppression"] is False
        assert filtered["suppressed"] is True
        assert filtered["totals"]["analyses"] is None
        industry_rows = {row["industry"]: row for row in filtered["by_industry"]}
        assert industry_rows["tech_saas"]["suppressed"] is True
        assert industry_rows["tech_saas"]["analyses"] is None
        assert "complement_cohort_below_minimum" in industry_rows["tech_saas"]["suppression_reasons"]
        assert industry_rows["finance_banking"]["suppressed"] is False
        assert industry_rows["finance_banking"]["analyses"] == 5
        profile_rows = {row["profile"]: row for row in filtered["by_profile"]}
        assert profile_rows["startup"]["suppressed"] is True
        assert profile_rows["startup"]["analyses"] is None
        assert filtered["reconciliation"]["rows_scanned"] is None
        assert filtered["reconciliation"]["included"] is None
        assert filtered["excluded"]["unlinked_keyword_events"] is None

    async def test_joint_profile_and_plan_filter_complement_is_suppressed(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        async def seed(profile: str, plan: str, count: int) -> None:
            users = await _seed_analysis_cohort(
                db_session,
                count=count,
                industry="tech_saas",
                profile=profile,
                plan=plan,
                score=65.0,
            )
            await _seed_keyword_cohort(
                db_session,
                user_ids=users,
                industry="tech_saas",
                profile=profile,
                hits=3,
                total=20,
            )

        await seed("startup", "pro", 5)
        await seed("startup", "free", 5)
        await seed("enterprise", "pro", 5)
        await seed("enterprise", "free", 2)
        admin = await _admin_headers(db_session)
        # Each single filter's complement has 7 users (publishable), but the
        # joint complement for profile=startup&plan=pro has only 2 users.
        single = (await client.get(f"{ENDPOINT}?profile=startup", headers=admin)).json()
        assert single["suppressed"] is False
        assert single["totals"]["analyses"] == 10
        assert single["suppression"]["joint_complement_suppression"] is False

        filtered = (
            await client.get(
                f"{ENDPOINT}?profile=startup&plan=pro", headers=admin
            )
        ).json()
        assert filtered["suppressed"] is True
        assert filtered["suppression"]["filter_complement_suppression"] is True
        assert filtered["suppression"]["joint_complement_suppression"] is True
        assert filtered["suppression"]["profile_complement_suppression"] is False
        assert filtered["suppression"]["plan_complement_suppression"] is False
        assert filtered["totals"]["analyses"] is None
        tech_row = {row["industry"]: row for row in filtered["by_industry"]}["tech_saas"]
        assert tech_row["suppressed"] is True
        assert tech_row["analyses"] is None
        assert "complement_cohort_below_minimum" in tech_row["suppression_reasons"]
        assert filtered["reconciliation"]["rows_scanned"] is None
        assert filtered["reconciliation"]["included"] is None

    async def test_industry_filter_complement_suppression_blocks_differencing(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        tech_users = await _seed_analysis_cohort(
            db_session, count=10, industry="tech_saas", profile="startup", score=80.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=tech_users,
            industry="tech_saas",
            profile="startup",
            hits=10,
            total=20,
        )
        # Keep the unfiltered healthcare row publishable (>=5 users) while
        # the hidden industry complement for the startup profile has only 1 user.
        visible_health_users = await _seed_analysis_cohort(
            db_session, count=5, industry="healthcare", profile="enterprise", score=66.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=visible_health_users,
            industry="healthcare",
            profile="enterprise",
            hits=5,
            total=20,
        )
        hidden_users = await _seed_analysis_cohort(
            db_session, count=1, industry="healthcare", profile="startup", score=37.0
        )
        await _seed_keyword_cohort(
            db_session,
            user_ids=hidden_users,
            industry="healthcare",
            profile="startup",
            hits=3,
            total=20,
        )
        admin = await _admin_headers(db_session)
        unfiltered = (await client.get(ENDPOINT, headers=admin)).json()
        assert unfiltered["suppressed"] is False
        assert unfiltered["totals"]["analyses"] == 16
        unfiltered_startup = {
            row["profile"]: row for row in unfiltered["by_profile"]
        }["startup"]
        assert unfiltered_startup["analyses"] == 11

        filtered = (await client.get(f"{ENDPOINT}?industry=tech_saas", headers=admin)).json()
        assert filtered["suppressed"] is True
        assert filtered["suppression"]["filter_complement_suppression"] is True
        assert filtered["suppression"]["industry_complement_suppression"] is True
        assert filtered["totals"]["analyses"] is None
        startup = {row["profile"]: row for row in filtered["by_profile"]}["startup"]
        assert startup["suppressed"] is True
        assert startup["analyses"] is None
        assert startup["keyword_hits"] is None
        assert "complement_cohort_below_minimum" in startup["suppression_reasons"]
        assert filtered["reconciliation"]["rows_scanned"] is None
        assert filtered["reconciliation"]["included"] is None

    async def test_keyword_event_truncation_keeps_newest_events(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        monkeypatch.setattr(coverage_module, "MAX_EVENT_ROWS", 5)
        users = await _seed_analysis_cohort(
            db_session, count=5, industry="tech_saas", profile="startup", score=70.0
        )
        now = datetime.now(UTC)
        for user_id in users:
            await _seed_event(
                db_session,
                user_id=user_id,
                industry="tech_saas",
                profile="startup",
                hits=1,
                misses=19,
                total=20,
                created_at=now - timedelta(hours=3),
            )
            await _seed_event(
                db_session,
                user_id=user_id,
                industry="tech_saas",
                profile="startup",
                hits=7,
                misses=13,
                total=20,
                created_at=now - timedelta(hours=1),
            )
        admin = await _admin_headers(db_session)
        payload = (await client.get(ENDPOINT, headers=admin)).json()
        assert payload["reconciliation"]["keyword_events_truncated"] is True
        assert payload["reconciliation"]["reconciled"] is False
        assert payload["reconciliation"]["keyword_events_scanned"] == 5
        assert payload["totals"]["suppressed"] is False
        assert payload["totals"]["keyword_hits"] == 35
        assert payload["totals"]["keyword_misses"] == 65
        assert payload["totals"]["keyword_sample_runs"] == 5
        assert payload["totals"]["keyword_sample_users"] == 5

    async def test_ats_score_worker_event_is_idempotent_per_job(
        self, db_session: AsyncSession, db_session_factory
    ):
        user_id, _headers = await _create_user(db_session, plan="pro")
        latex = (
            "\\documentclass{article}\n"
            "\\begin{document}\n"
            "\\textbf{Python} and Docker experience.\n"
            "\\end{document}\n"
        )
        job_id = str(uuid.uuid4())
        first = await record_ats_score_keyword_coverage(
            latex_content=latex,
            job_id=job_id,
            user_id=user_id,
            industry_key="tech_saas",
            has_job_description=True,
            session_factory=db_session_factory,
        )
        second = await record_ats_score_keyword_coverage(
            latex_content=latex,
            job_id=job_id,
            user_id=user_id,
            industry_key="tech_saas",
            has_job_description=True,
            session_factory=db_session_factory,
        )
        assert first is True
        assert second is False
        rows = (
            await db_session.execute(
                text(
                    "SELECT event_metadata FROM usage_analytics "
                    "WHERE action = :action AND user_id = :uid"
                ),
                {"action": ATS_KEYWORD_COVERAGE_ACTION, "uid": user_id},
            )
        ).mappings().all()
        assert len(rows) == 1
        metadata = rows[0]["event_metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        assert set(metadata) == {
            "industry",
            "profile",
            "keyword_hits",
            "keyword_total",
            "keyword_misses",
            "has_job_description",
            "source",
        }
        assert metadata["industry"] == "tech_saas"
        assert metadata["profile"] == "unknown"
        assert metadata["source"] == "ats_score"
        assert metadata["keyword_hits"] == 2
        assert metadata["keyword_total"] == TECH_KEYWORD_COUNT
        assert metadata["has_job_description"] is True

    async def test_record_optimization_writes_count_only_keyword_event(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_id, headers = await _create_user(db_session, plan="pro")
        resume_id = await _create_resume(db_session, user_id=user_id)
        response = await client.post(
            f"/resumes/{resume_id}/record-optimization",
            headers=headers,
            json={
                "original_latex": SECRET_RESUME,
                "optimized_latex": f"{SECRET_OPTIMIZED} python docker kubernetes",
                "job_description": SECRET_JD,
                "ats_score": 82.0,
                "ats_score_before": 41.5,
                "industry": "tech_saas",
                "profile": "startup",
                "changes_made": [{"section": "summary", "reason": SECRET_CHANGES}],
            },
        )
        assert response.status_code == 201, response.text
        rows = (
            await db_session.execute(
                text(
                    "SELECT event_metadata, ip_address, user_agent, device_fingerprint, resource_type "
                    "FROM usage_analytics "
                    "WHERE action = :action AND user_id = :uid"
                ),
                {"action": ATS_KEYWORD_COVERAGE_ACTION, "uid": user_id},
            )
        ).mappings().all()
        assert len(rows) == 1
        row = rows[0]
        metadata = row["event_metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        assert set(metadata) == {
            "industry",
            "profile",
            "keyword_hits",
            "keyword_total",
            "keyword_misses",
            "has_job_description",
            "source",
        }
        assert metadata["industry"] == "tech_saas"
        assert metadata["profile"] == "startup"
        assert metadata["keyword_hits"] == 3
        assert metadata["keyword_total"] == TECH_KEYWORD_COUNT
        assert metadata["keyword_misses"] == TECH_KEYWORD_COUNT - 3
        assert metadata["has_job_description"] is True
        assert metadata["source"] == "optimization"
        assert row["ip_address"] is None
        assert row["user_agent"] is None
        assert row["device_fingerprint"] is None
        serialized = json.dumps(metadata)
        for forbidden in (
            SECRET_RESUME,
            SECRET_OPTIMIZED,
            SECRET_JD,
            SECRET_CHANGES,
            "python",
            "docker",
            "kubernetes",
            "keywords",
        ):
            assert forbidden not in serialized
        # Only the count-only event exists for this optimization; no keyword
        # strings or JD text were written anywhere in the analytics row.
        full_row = (
            await db_session.execute(
                text(
                    "SELECT action, resource_type, event_metadata::text AS metadata_text "
                    "FROM usage_analytics WHERE id IS NOT NULL AND user_id = :uid"
                ),
                {"uid": user_id},
            )
        ).mappings().all()
        assert len(full_row) == 1
        assert full_row[0]["metadata_text"] is not None
        for forbidden in (SECRET_RESUME, SECRET_OPTIMIZED, SECRET_JD, SECRET_CHANGES):
            assert forbidden not in full_row[0]["metadata_text"]

    async def test_ats_score_sync_writes_count_only_keyword_event(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        latex = (
            "\\documentclass{article}\n"
            "\\begin{document}\n"
            f"{SECRET_RESUME} python docker kubernetes\n"
            "\\end{document}\n"
        )
        response = await client.post(
            "/ats/score",
            json={
                "latex_content": latex,
                "job_description": f"{SECRET_JD} python docker kubernetes",
                "industry_override": "tech_saas",
                "async_processing": False,
            },
        )
        assert response.status_code == 200, response.text
        rows = (
            await db_session.execute(
                text(
                    "SELECT event_metadata, user_id, ip_address, user_agent, device_fingerprint "
                    "FROM usage_analytics WHERE action = :action AND user_id IS NULL"
                ),
                {"action": ATS_KEYWORD_COVERAGE_ACTION},
            )
        ).mappings().all()
        assert len(rows) == 1
        row = rows[0]
        metadata = row["event_metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        assert set(metadata) == {
            "industry",
            "profile",
            "keyword_hits",
            "keyword_total",
            "keyword_misses",
            "has_job_description",
            "source",
        }
        assert metadata["source"] == "ats_score"
        assert metadata["has_job_description"] is True
        assert metadata["keyword_hits"] <= metadata["keyword_total"]
        assert metadata["keyword_hits"] + metadata["keyword_misses"] == metadata["keyword_total"]
        assert row["user_id"] is None
        assert row["ip_address"] is None
        assert row["user_agent"] is None
        assert row["device_fingerprint"] is None
        serialized = json.dumps(metadata)
        for forbidden in (
            SECRET_RESUME,
            SECRET_JD,
            "python",
            "docker",
            "kubernetes",
        ):
            assert forbidden not in serialized
