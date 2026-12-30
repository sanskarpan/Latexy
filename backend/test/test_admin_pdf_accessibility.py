"""Admin PDF accessibility/tagging analytics: authz, aggregation, suppression, privacy."""

from __future__ import annotations

import ast
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import admin_pdf_accessibility_service as accessibility_service

ENDPOINT = "/admin/analytics/pdf-accessibility"
BACKEND = Path(__file__).resolve().parents[1]
PREFIX = "test_pdf_a11y"
ANCHOR = datetime(2035, 1, 1, 12, 0, tzinfo=timezone.utc)
SECRET_LATEX = r"\documentclass{article}\begin{document}secret document marker 2149\end{document}"
SECRET_TEXT = "private resume text 2149 must never be returned"
SECRET_MARKER = "secret_document_marker_2149"
SECRET_HASH = "f" * 64
_UNSET = object()


def _token(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _report(**overrides):
    base = {
        "schema_version": 1,
        "tagged": "yes",
        "structure_tree": "present",
        "pdfua_status": "pass",
        "validator": "verapdf",
        "validator_version": "1.26.2",
        "language": "en-US",
        "failure_reason": None,
        "compiler": "pdflatex",
        "compiler_version": "3.14159265",
        "engine_fingerprint": "oci:sha256:abc",
    }
    base.update(overrides)
    return base


async def _create_user(
    db: AsyncSession,
    user_ids: list[str],
    *,
    role: str = "user",
    plan: str = "pro",
    is_test_account: bool = False,
) -> tuple[str, dict[str, str]]:
    user_id = str(uuid.uuid4())
    token = f"test_sess_{uuid.uuid4().hex}"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, is_test_account) "
            "VALUES (:id, :email, :name, :role, true, :plan, 'active', false, :is_test)"
        ),
        {
            "id": user_id,
            "email": f"{PREFIX}_{user_id.replace('-', '')}@example.com",
            "name": "PDF Accessibility User",
            "role": role,
            "plan": plan,
            "is_test": is_test_account,
        },
    )
    await db.execute(
        text('INSERT INTO session (id, "userId", "expiresAt", token) VALUES (:id, :uid, :exp, :tok)'),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(timezone.utc) + timedelta(days=1),
            "tok": token,
        },
    )
    await db.commit()
    user_ids.append(user_id)
    return user_id, {"Authorization": f"Bearer {token}"}


async def _seed_template(db: AsyncSession, template_ids: list[str], name: str | None = None) -> str:
    template_id = str(uuid.uuid4())
    label = name or f"test_tmpl_{PREFIX}_{uuid.uuid4().hex[:8]}"
    await db.execute(
        text(
            "INSERT INTO resume_templates (id, name, category, latex_content, is_active) "
            "VALUES (:id, :name, 'test', 'template', true)"
        ),
        {"id": template_id, "name": label},
    )
    await db.commit()
    template_ids.append(template_id)
    return template_id


async def _seed_compile(
    db: AsyncSession,
    user_id: str,
    *,
    job_ids: list[str],
    template_id: str | None = None,
    plan: str | None = "pro",
    compiler: str = "pdflatex",
    created_at: datetime | None = None,
    accessibility=_UNSET,
    include_accessibility: bool = True,
    result_payload: dict | None = None,
) -> str:
    job_id = f"{PREFIX}_{uuid.uuid4().hex}"
    compilation_id = str(uuid.uuid4())
    created = created_at or ANCHOR
    if accessibility is _UNSET:
        stored_accessibility = _report() if include_accessibility else None
    else:
        stored_accessibility = accessibility
    await db.execute(
        text(
            "INSERT INTO compilations "
            "(id, user_id, job_id, status, plan_family, compiler, template_id, created_at, "
            "pdf_accessibility) "
            "VALUES (:id, :uid, :job, 'completed', :plan, :compiler, :template, :created, "
            "CAST(:accessibility AS jsonb))"
        ),
        {
            "id": compilation_id,
            "uid": user_id,
            "job": job_id,
            "plan": plan,
            "compiler": compiler,
            "template": template_id,
            "created": created,
            "accessibility": (
                json.dumps(stored_accessibility)
                if stored_accessibility is not None
                else None
            ),
        },
    )
    if result_payload is not None:
        payload = result_payload
    else:
        payload = None
        if include_accessibility:
            quality_payload = {
                "schema_version": 1,
                "status": "checked",
                "pdf_sha256": SECRET_HASH,
                "source_sha256": SECRET_HASH,
                "warnings": [],
            }
            if accessibility is not _UNSET and accessibility is not None:
                quality_payload["accessibility"] = accessibility
            payload = {"pdf_quality": quality_payload}
    await db.execute(
        text(
            "INSERT INTO job_finalizations "
            "(id, job_id, user_id, job_type, compilation_id, state, owner_epoch, "
            "result_payload, expires_at, created_at, updated_at) "
            "VALUES (:id, :job, :uid, 'combined', :comp, 'completed', 1, "
            "CAST(:payload AS jsonb), :expires, :created, :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "job": job_id,
            "uid": user_id,
            "comp": compilation_id,
            "payload": json.dumps(payload if payload is not None else {}),
            "expires": created + timedelta(days=30),
            "created": created,
        },
    )
    await db.commit()
    job_ids.append(job_id)
    return job_id


async def _cleanup(
    db: AsyncSession,
    *,
    job_ids: list[str],
    user_ids: list[str],
    template_ids: list[str],
) -> None:
    # Roll back any failed statement from the test body so cleanup statements
    # can run and any original assertion/error is surfaced instead of masked.
    await db.rollback()
    for job_id in job_ids:
        await db.execute(text("DELETE FROM job_finalizations WHERE job_id = :job"), {"job": job_id})
        await db.execute(text("DELETE FROM compilations WHERE job_id = :job"), {"job": job_id})
    for template_id in template_ids:
        await db.execute(text("DELETE FROM resume_templates WHERE id = :id"), {"id": template_id})
    for user_id in user_ids:
        await db.execute(text("DELETE FROM session WHERE \"userId\" = :uid"), {"uid": user_id})
        await db.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
    await db.commit()


def _params(day: date = date(2035, 1, 1), **extra: object) -> dict[str, str]:
    params = {"start_date": day.isoformat(), "end_date": day.isoformat()}
    params.update({key: str(value) for key, value in extra.items() if value is not None})
    return params


class TestPdfAccessibilityEndpoint:
    async def test_admin_authz_and_experimental_unvalidated_metadata(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_ids: list[str] = []
        job_ids: list[str] = []
        template_ids: list[str] = []
        try:
            _normal_id, normal_headers = await _create_user(db_session, user_ids, role="user")
            _admin_id, admin_headers = await _create_user(db_session, user_ids, role="admin")

            anonymous = await client.get(ENDPOINT, params=_params(), headers={})
            assert anonymous.status_code in {401, 403}
            forbidden = await client.get(ENDPOINT, params=_params(), headers=normal_headers)
            assert forbidden.status_code == 403
            ok = await client.get(ENDPOINT, params=_params(), headers=admin_headers)
            assert ok.status_code == 200, ok.text
            body = ok.json()

            assert body["schema_version"] == 1
            assert body["experimental"] is True
            assert body["pdfua_compliance_claimed"] is False
            assert body["pdfua_validator_evidence_required"] is True
            assert body["issue_url"] == "https://github.com/sanskarpan/Latexy/issues/1288"
            assert body["issue_reference"] == "#1288"
            assert "experimental" in body["disclosure"].lower()
            assert "not a PDF/UA compliance claim" in body["disclosure"]
            assert "experimental" in body["labels"]["unvalidated"].lower()
            assert "not validated as pdf/ua" in body["labels"]["unvalidated"].lower()
            assert set(body["definitions"]) == {
                "tagged",
                "structure_tree",
                "pdfua_status",
                "language",
                "failure_reason",
                "tagging_status",
                "tagging_fallback_reason",
                "validator_flavour",
                "compiler",
            }
            assert body["period"]["timezone"] == "UTC"
            assert body["period"]["half_open"] is True
            assert body["cohort"]["include_test_accounts"] is False
            assert body["suppressed"] is False
            assert body["totals"]["compilations"] == 0
            assert body["privacy"]["aggregate_only"] is True
            assert body["privacy"]["per_user_rows"] is False
            assert body["privacy"]["document_content_stored"] is False
            assert any(body["issue_url"] in note for note in body["notes"])
        finally:
            await _cleanup(
                db_session,
                job_ids=job_ids,
                user_ids=user_ids,
                template_ids=template_ids,
            )

    async def test_aggregation_by_template_and_plan_counts_and_unknown_distinct(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_ids: list[str] = []
        job_ids: list[str] = []
        template_ids: list[str] = []
        try:
            user_id, _ = await _create_user(db_session, user_ids)
            _admin_id, admin_headers = await _create_user(db_session, user_ids, role="admin")
            template_a = await _seed_template(
                db_session, template_ids, "test_tmpl_pdfa11y_classic"
            )
            template_b = await _seed_template(
                db_session, template_ids, "test_tmpl_pdfa11y_modern"
            )

            # Template A + plan pro: five compilations spanning every status.
            await _seed_compile(
                db_session, user_id, job_ids=job_ids, template_id=template_a, plan="pro",
                accessibility=_report(),
            )
            await _seed_compile(
                db_session, user_id, job_ids=job_ids, template_id=template_a, plan="pro",
                accessibility=_report(
                    pdfua_status="fail",
                    validator="verapdf",
                    failure_reason="verapdf_failed",
                ),
            )
            await _seed_compile(
                db_session, user_id, job_ids=job_ids, template_id=template_a, plan="pro",
                accessibility=_report(
                    tagged="no",
                    structure_tree="missing",
                    pdfua_status="not_validated",
                    validator="none",
                    validator_version=None,
                    language=None,
                    failure_reason="untagged_pdf",
                    compiler_version=None,
                    engine_fingerprint=None,
                ),
            )
            await _seed_compile(
                db_session, user_id, job_ids=job_ids, template_id=template_a, plan="pro",
                accessibility=_report(
                    tagged="unknown",
                    structure_tree="unknown",
                    pdfua_status="unavailable",
                    validator="none",
                    validator_version=None,
                    language=None,
                    failure_reason="structure_unparseable",
                ),
            )
            await _seed_compile(
                db_session, user_id, job_ids=job_ids, template_id=template_a, plan="pro",
                include_accessibility=False,
            )
            # Template A + plan free: five tagged passing compilations.
            for _ in range(5):
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=template_a, plan="free",
                    accessibility=_report(language="de-DE"),
                )
            # Template B + plan free: five untagged compilations.
            for _ in range(5):
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=template_b, plan="free",
                    compiler="xelatex",
                    accessibility=_report(
                        tagged="no",
                        structure_tree="missing",
                        pdfua_status="not_validated",
                        validator="none",
                        validator_version=None,
                        language=None,
                        failure_reason="untagged_pdf",
                        compiler="xelatex",
                        compiler_version="0.999",
                        engine_fingerprint="oci:sha256:def",
                    ),
                )

            response = await client.get(ENDPOINT, params=_params(), headers=admin_headers)
            assert response.status_code == 200, response.text
            body = response.json()

            assert body["suppressed"] is False
            totals = body["totals"]
            assert totals["compilations"] == 15
            assert totals["tagged"] == {"yes": 7, "no": 6, "unknown": 2}
            assert totals["structure_tree"] == {"present": 7, "missing": 6, "unknown": 2}
            assert totals["pdfua_status"] == {
                "pass": 6,
                "fail": 1,
                "not_validated": 6,
                "unavailable": 2,
            }
            assert totals["validator"] == {"verapdf": 7, "none": 8}
            assert totals["language"]["present"] == 7
            assert totals["language"]["missing"] == 8
            languages = {item["language"]: item for item in totals["language"]["languages"]}
            assert set(languages) == {"de-DE", "other"}
            assert languages["de-DE"]["compilations"] == 5
            assert languages["other"]["compilations"] == 2
            assert "label" in languages["other"]
            failures = {item["reason"]: item["count"] for item in totals["failure_reasons"]}
            assert failures["untagged_pdf"] == 6
            assert failures["report_missing"] == 1
            assert failures["structure_unparseable"] == 1
            assert failures["verapdf_failed"] == 1
            identities = {
                (item["compiler"], item["compiler_version"], item["engine_fingerprint"]): item["compilations"]
                for item in totals["compiler_versions"]
            }
            assert identities[("pdflatex", "3.14159265", "oci:sha256:abc")] == 8
            assert identities[("xelatex", "0.999", "oci:sha256:def")] == 5
            assert identities[("other", None, None)] == 2
            assert body["reconciliation"]["missing_reports"] == 1
            assert body["reconciliation"]["invalid_reports"] == 0
            assert body["reconciliation"]["missing_or_invalid_reports"] == 1

            by_template = {row["template_label"]: row for row in body["by_template"]}
            assert set(by_template) == {"test_tmpl_pdfa11y_classic", "test_tmpl_pdfa11y_modern"}
            classic = by_template["test_tmpl_pdfa11y_classic"]
            assert classic["compilations"] == 10
            assert classic["tagged"]["yes"] == 7
            assert classic["tagged"]["no"] == 1
            assert classic["tagged"]["unknown"] == 2
            classic_languages = {item["language"]: item for item in classic["language"]["languages"]}
            assert set(classic_languages) == {"de-DE", "other"}
            assert classic_languages["de-DE"]["compilations"] == 5
            assert classic_languages["other"]["compilations"] == 2
            modern = by_template["test_tmpl_pdfa11y_modern"]
            assert modern["compilations"] == 5
            assert modern["tagged"]["no"] == 5
            assert modern["pdfua_status"]["not_validated"] == 5

            by_plan = {row["plan"]: row for row in body["by_plan"]}
            assert by_plan["pro"]["compilations"] == 5
            assert by_plan["free"]["compilations"] == 10

            groups = {
                (row["template_label"], row["plan"]): row for row in body["groups"]
            }
            assert set(groups) == {
                ("test_tmpl_pdfa11y_classic", "pro"),
                ("test_tmpl_pdfa11y_classic", "free"),
                ("test_tmpl_pdfa11y_modern", "free"),
            }
            group = groups[("test_tmpl_pdfa11y_classic", "pro")]
            assert group["tagged"] == {"yes": 2, "no": 1, "unknown": 2}
            assert group["structure_tree"] == {"present": 2, "missing": 1, "unknown": 2}
            assert group["pdfua_status"] == {
                "pass": 1,
                "fail": 1,
                "not_validated": 1,
                "unavailable": 2,
            }
            assert group["validator"] == {"verapdf": 2, "none": 3}
            assert group["language"]["present"] == 2
            assert group["language"]["missing"] == 3
            assert group["language"]["languages"] == [
                {
                    "language": "other",
                    "label": accessibility_service.OTHER_LANGUAGE_LABEL,
                    "compilations": 2,
                }
            ]
            group_identities = {
                item["compiler"]: item for item in group["compiler_versions"]
            }
            assert set(group_identities) == {"other"}
            assert group_identities["other"]["compilations"] == 5
            assert "label" in group_identities["other"]
            group_failures = {item["reason"]: item["count"] for item in group["failure_reasons"]}
            assert group_failures["report_missing"] == 1
            assert group_failures["untagged_pdf"] == 1
            assert group_failures["structure_unparseable"] == 1
            assert group_failures["verapdf_failed"] == 1
            # Unknown is distinct from proven untagged/failed.
            assert group["tagged"]["unknown"] == 2
            assert group["tagged"]["no"] == 1
            assert group["pdfua_status"]["unavailable"] == 2
            assert group["pdfua_status"]["fail"] == 1
        finally:
            await _cleanup(
                db_session,
                job_ids=job_ids,
                user_ids=user_ids,
                template_ids=template_ids,
            )

    async def test_tagging_status_and_fallback_metrics(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_ids: list[str] = []
        job_ids: list[str] = []
        template_ids: list[str] = []
        try:
            user_id, _ = await _create_user(db_session, user_ids)
            _admin_id, admin_headers = await _create_user(db_session, user_ids, role="admin")
            template_id = await _seed_template(
                db_session, template_ids, "test_tmpl_pdfa11y_tagging"
            )
            await _seed_compile(
                db_session, user_id, job_ids=job_ids, template_id=template_id, plan="pro",
                accessibility=_report(
                    tagging_status="applied",
                    validator="verapdf",
                    validator_flavour="ua2",
                    pdfua_status="pass",
                ),
            )
            await _seed_compile(
                db_session, user_id, job_ids=job_ids, template_id=template_id, plan="pro",
                accessibility=_report(
                    tagging_status="applied",
                    validator="verapdf",
                    validator_flavour="ua2",
                    pdfua_status="pass",
                ),
            )
            await _seed_compile(
                db_session, user_id, job_ids=job_ids, template_id=template_id, plan="pro",
                accessibility=_report(
                    tagged="no",
                    structure_tree="missing",
                    pdfua_status="not_validated",
                    validator="none",
                    validator_version=None,
                    failure_reason="untagged_pdf",
                    tagging_status="fallback",
                    tagging_fallback_reason="feature_disabled",
                ),
            )
            await _seed_compile(
                db_session, user_id, job_ids=job_ids, template_id=template_id, plan="pro",
                accessibility=_report(
                    tagged="no",
                    structure_tree="missing",
                    pdfua_status="not_validated",
                    validator="none",
                    validator_version=None,
                    failure_reason="untagged_pdf",
                    tagging_status="fallback",
                    tagging_fallback_reason="untagged_output",
                ),
            )
            await _seed_compile(
                db_session, user_id, job_ids=job_ids, template_id=template_id, plan="pro",
                accessibility=_report(),
            )

            response = await client.get(ENDPOINT, params=_params(), headers=admin_headers)
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["totals"]["tagging_status"] == {
                "not_requested": 1,
                "applied": 2,
                "fallback": 2,
            }
            fallback = {
                item["reason"]: item for item in body["totals"]["tagging_fallback_reasons"]
            }
            assert set(fallback) == {"feature_disabled", "untagged_output"}
            assert fallback["feature_disabled"]["count"] == 1
            assert fallback["untagged_output"]["count"] == 1
            assert fallback["feature_disabled"]["label"]
            assert body["privacy"]["aggregate_only"] is True
            assert body["privacy"]["per_user_rows"] is False
            assert "secret_document_marker_2149" not in response.text
        finally:
            await _cleanup(
                db_session, job_ids=job_ids, user_ids=user_ids, template_ids=template_ids
            )

    async def test_pass_without_validator_evidence_is_downgraded(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_ids: list[str] = []
        job_ids: list[str] = []
        template_ids: list[str] = []
        try:
            user_id, _ = await _create_user(db_session, user_ids)
            _admin_id, admin_headers = await _create_user(db_session, user_ids, role="admin")
            template_id = await _seed_template(db_session, template_ids)
            for _ in range(5):
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=template_id, plan="pro",
                    accessibility=_report(
                        pdfua_status="pass",
                        validator="none",
                        validator_version=None,
                        failure_reason=None,
                    ),
                )

            response = await client.get(ENDPOINT, params=_params(), headers=admin_headers)
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["totals"]["pdfua_status"]["pass"] == 0
            assert body["totals"]["pdfua_status"]["unavailable"] == 5
            assert body["totals"]["validator"] == {"verapdf": 0, "none": 5}
            failures = {item["reason"]: item["count"] for item in body["totals"]["failure_reasons"]}
            assert failures["verapdf_unavailable"] == 5
        finally:
            await _cleanup(
                db_session, job_ids=job_ids, user_ids=user_ids, template_ids=template_ids
            )

    async def test_suppression_under_five_for_filtered_and_small_groups(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_ids: list[str] = []
        job_ids: list[str] = []
        template_ids: list[str] = []
        try:
            user_id, _ = await _create_user(db_session, user_ids)
            _admin_id, admin_headers = await _create_user(db_session, user_ids, role="admin")
            small_template = await _seed_template(
                db_session, template_ids, "test_tmpl_pdfa11y_small"
            )
            for _ in range(4):
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=small_template, plan="pro",
                    accessibility=_report(),
                )

            suppressed = await client.get(
                ENDPOINT,
                params=_params(template_id=small_template, plan="pro"),
                headers=admin_headers,
            )
            assert suppressed.status_code == 200, suppressed.text
            payload = suppressed.json()
            assert payload["suppressed"] is True
            assert payload["suppression"]["filtered_suppressed"] is True
            assert payload["minimum_compilations"] == 5
            assert payload["totals"]["compilations"] == 0
            assert payload["groups"] == []
            assert payload["by_template"] == []
            assert payload["by_plan"] == []
            assert payload["suppression"]["hidden_templates"] == 1
            assert payload["suppression"]["hidden_plans"] == 1
            assert payload["suppression"]["hidden_groups"] == 1
            for field in (
                "rows_scanned",
                "joined_finalizations",
                "missing_reports",
                "invalid_reports",
                "missing_or_invalid_reports",
                "invalid_records",
            ):
                assert payload["reconciliation"][field] is None
            assert payload["reconciliation"]["hidden_by_suppression"] is True
            assert isinstance(payload["reconciliation"]["rows_truncated"], bool)

            await _seed_compile(
                db_session, user_id, job_ids=job_ids, template_id=small_template, plan="pro",
                accessibility=_report(),
            )
            visible = await client.get(
                ENDPOINT,
                params=_params(template_id=small_template, plan="pro"),
                headers=admin_headers,
            )
            assert visible.status_code == 200, visible.text
            visible_payload = visible.json()
            assert visible_payload["suppressed"] is False
            assert visible_payload["totals"]["compilations"] == 5
            assert len(visible_payload["groups"]) == 1
            assert len(visible_payload["by_template"]) == 1
            assert len(visible_payload["by_plan"]) == 1

            # A small group next to a visible group stays hidden without leaking its label.
            small_other = await _seed_template(
                db_session, template_ids, "test_tmpl_pdfa11y_hidden"
            )
            for _ in range(4):
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=small_other, plan="free",
                    accessibility=_report(),
                )
            mixed = await client.get(ENDPOINT, params=_params(), headers=admin_headers)
            assert mixed.status_code == 200, mixed.text
            mixed_payload = mixed.json()
            # Complementary suppression: a single hidden group withholds totals
            # and visible rows so totals minus rows cannot isolate the hidden cohort.
            assert mixed_payload["suppressed"] is True
            assert mixed_payload["totals"]["compilations"] == 0
            assert mixed_payload["groups"] == []
            assert mixed_payload["by_template"] == []
            assert mixed_payload["by_plan"] == []
            assert mixed_payload["suppression"]["complementary_suppressed"] is True
            assert mixed_payload["suppression"]["filtered_suppressed"] is False
            assert mixed_payload["suppression"]["hidden_templates"] == 1
            assert mixed_payload["suppression"]["hidden_plans"] == 1
            assert mixed_payload["suppression"]["hidden_groups"] == 1
            assert mixed_payload["reconciliation"]["rows_scanned"] is None
            assert mixed_payload["reconciliation"]["missing_or_invalid_reports"] is None
            assert "test_tmpl_pdfa11y_hidden" not in mixed.text
            assert small_other not in mixed.text
            assert "test_tmpl_pdfa11y_small" not in mixed.text
        finally:
            await _cleanup(
                db_session, job_ids=job_ids, user_ids=user_ids, template_ids=template_ids
            )

    async def test_period_half_open_utc_filters_and_invalid_range(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_ids: list[str] = []
        job_ids: list[str] = []
        template_ids: list[str] = []
        try:
            user_id, _ = await _create_user(db_session, user_ids)
            _admin_id, admin_headers = await _create_user(db_session, user_ids, role="admin")
            template_a = await _seed_template(db_session, template_ids)
            template_b = await _seed_template(db_session, template_ids)

            start = datetime(2035, 1, 10, tzinfo=timezone.utc)
            end = datetime(2035, 1, 13, tzinfo=timezone.utc)  # half-open end (Jan 10-12)
            included_times = [
                start,
                datetime(2035, 1, 10, 12, tzinfo=timezone.utc),
                datetime(2035, 1, 11, 12, tzinfo=timezone.utc),
                datetime(2035, 1, 12, 12, tzinfo=timezone.utc),
                end - timedelta(seconds=1),
            ]
            for when in included_times:
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=template_a, plan="pro",
                    created_at=when, accessibility=_report(),
                )
            for when in (
                start - timedelta(seconds=1),
                end,
                end + timedelta(seconds=1),
                start - timedelta(days=2),
                end + timedelta(days=2),
            ):
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=template_a, plan="pro",
                    created_at=when, accessibility=_report(),
                )
            # Different plan and template inside the period.
            for _ in range(5):
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=template_a, plan="free",
                    created_at=start + timedelta(hours=1), accessibility=_report(),
                )
            for _ in range(5):
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=template_b, plan="pro",
                    created_at=start + timedelta(hours=1), accessibility=_report(),
                )

            response = await client.get(
                ENDPOINT,
                params={
                    "start_date": "2035-01-10",
                    "end_date": "2035-01-12",
                    "include_internal": "false",
                },
                headers=admin_headers,
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["period"]["timezone"] == "UTC"
            assert body["period"]["half_open"] is True
            assert body["totals"]["compilations"] == 15
            assert body["filters"]["start_date"] == "2035-01-10"
            assert body["filters"]["end_date"] == "2035-01-12"

            plan_filtered = await client.get(
                ENDPOINT,
                params={
                    "start_date": "2035-01-10",
                    "end_date": "2035-01-12",
                    "plan": "free",
                },
                headers=admin_headers,
            )
            assert plan_filtered.status_code == 200, plan_filtered.text
            plan_body = plan_filtered.json()
            assert plan_body["totals"]["compilations"] == 5
            assert plan_body["filters"]["plan"] == "free"
            assert {row["plan"] for row in plan_body["by_plan"]} == {"free"}

            template_filtered = await client.get(
                ENDPOINT,
                params={
                    "start_date": "2035-01-10",
                    "end_date": "2035-01-12",
                    "template_id": template_a,
                    "plan": "pro",
                },
                headers=admin_headers,
            )
            assert template_filtered.status_code == 200, template_filtered.text
            template_body = template_filtered.json()
            assert template_body["totals"]["compilations"] == 5
            assert template_body["filters"]["template_id"] == template_a
            assert {row["template_id"] for row in template_body["by_template"]} == {template_a}

            bad_order = await client.get(
                ENDPOINT,
                params={"start_date": "2035-01-12", "end_date": "2035-01-10"},
                headers=admin_headers,
            )
            assert bad_order.status_code == 422
            too_long = await client.get(
                ENDPOINT,
                params={"start_date": "2034-01-01", "end_date": "2035-06-01"},
                headers=admin_headers,
            )
            assert too_long.status_code == 422
            bad_template = await client.get(
                ENDPOINT,
                params={"template_id": "not-a-uuid"},
                headers=admin_headers,
            )
            assert bad_template.status_code == 422
            bad_plan = await client.get(
                ENDPOINT,
                params={"plan": "NOT A PLAN"},
                headers=admin_headers,
            )
            assert bad_plan.status_code == 422
            bad_days = await client.get(
                ENDPOINT,
                params={"days": "0"},
                headers=admin_headers,
            )
            assert bad_days.status_code == 422
        finally:
            await _cleanup(
                db_session, job_ids=job_ids, user_ids=user_ids, template_ids=template_ids
            )

    async def test_privacy_never_returns_document_content_or_identifiers(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_ids: list[str] = []
        job_ids: list[str] = []
        template_ids: list[str] = []
        try:
            user_id, _ = await _create_user(db_session, user_ids)
            _admin_id, admin_headers = await _create_user(db_session, user_ids, role="admin")
            template_id = await _seed_template(
                db_session, template_ids, "test_tmpl_pdfa11y_privacy"
            )
            for _ in range(5):
                payload = {
                    "optimized_latex": SECRET_LATEX,
                    "resume_text": SECRET_TEXT,
                    "artifact": {
                        "artifact_id": "a" * 64,
                        "pdf_sha256": SECRET_HASH,
                        "source_sha256": SECRET_HASH,
                        "preview_url": f"/download/{PREFIX}/preview",
                    },
                    "pdf_quality": {
                        "schema_version": 1,
                        "status": "checked",
                        "pdf_sha256": SECRET_HASH,
                        "source_sha256": SECRET_HASH,
                        "warnings": [],
                        "accessibility": _report(compiler_version="3.14159265"),
                    },
                }
                await _seed_compile(
                    db_session,
                    user_id,
                    job_ids=job_ids,
                    template_id=template_id,
                    plan="pro",
                    accessibility=_report(compiler_version="3.14159265"),
                    result_payload=payload,
                )

            response = await client.get(ENDPOINT, params=_params(), headers=admin_headers)
            assert response.status_code == 200, response.text
            text_body = response.text
            assert SECRET_LATEX not in text_body
            assert SECRET_TEXT not in text_body
            assert SECRET_MARKER not in text_body
            assert SECRET_HASH not in text_body
            assert user_id not in text_body
            for job_id in job_ids:
                assert job_id not in text_body
            assert "optimized_latex" not in text_body
            assert "pdf_sha256" not in text_body
            assert "source_sha256" not in text_body
            assert "user_id" not in text_body
            assert "job_id" not in text_body
            assert "resume_id" not in text_body
            assert "artifact" not in text_body
            assert "@example.com" not in text_body
            body = response.json()
            assert body["privacy"]["aggregate_only"] is True
            assert body["privacy"]["per_user_rows"] is False
            assert body["privacy"]["document_content_stored"] is False
            assert body["totals"]["compilations"] == 5
        finally:
            await _cleanup(
                db_session, job_ids=job_ids, user_ids=user_ids, template_ids=template_ids
            )

    async def test_internal_accounts_excluded_by_default_and_toggleable(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_ids: list[str] = []
        job_ids: list[str] = []
        template_ids: list[str] = []
        try:
            real_id, _ = await _create_user(db_session, user_ids, is_test_account=False)
            test_id, _ = await _create_user(db_session, user_ids, is_test_account=True)
            _admin_id, admin_headers = await _create_user(db_session, user_ids, role="admin")
            template_id = await _seed_template(db_session, template_ids)
            for _ in range(5):
                await _seed_compile(
                    db_session, real_id, job_ids=job_ids, template_id=template_id, plan="pro",
                    accessibility=_report(),
                )
                await _seed_compile(
                    db_session, test_id, job_ids=job_ids, template_id=template_id, plan="pro",
                    accessibility=_report(),
                )

            default = await client.get(ENDPOINT, params=_params(), headers=admin_headers)
            assert default.status_code == 200, default.text
            assert default.json()["totals"]["compilations"] == 5
            assert default.json()["cohort"]["include_test_accounts"] is False

            included = await client.get(
                ENDPOINT,
                params=_params(include_internal="true"),
                headers=admin_headers,
            )
            assert included.status_code == 200, included.text
            assert included.json()["totals"]["compilations"] == 10
            assert included.json()["cohort"]["include_test_accounts"] is True
        finally:
            await _cleanup(
                db_session, job_ids=job_ids, user_ids=user_ids, template_ids=template_ids
            )


class TestPdfAccessibilityPrivacyAndCounting:
    async def test_language_injection_never_returned_and_small_buckets_folded(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_ids: list[str] = []
        job_ids: list[str] = []
        template_ids: list[str] = []
        try:
            user_id, _ = await _create_user(db_session, user_ids)
            _admin_id, admin_headers = await _create_user(db_session, user_ids, role="admin")
            template_id = await _seed_template(
                db_session, template_ids, "test_tmpl_pdfa11y_injection"
            )
            # Legacy/synthetic raw tag and sub-threshold compiler identities.
            for index in range(5):
                await _seed_compile(
                    db_session,
                    user_id,
                    job_ids=job_ids,
                    template_id=template_id,
                    plan="pro",
                    accessibility=_report(
                        language="en-JohnSmit",
                        compiler_version="3.14159265" if index < 3 else "3.2",
                    ),
                )

            response = await client.get(ENDPOINT, params=_params(), headers=admin_headers)
            assert response.status_code == 200, response.text
            assert "JohnSmit" not in response.text
            assert "3.14159265" not in response.text
            assert "3.2" not in response.text
            body = response.json()
            assert body["totals"]["compilations"] == 5
            assert body["totals"]["language"]["present"] == 5
            assert body["totals"]["language"]["languages"] == [
                {
                    "language": "other",
                    "label": accessibility_service.OTHER_LANGUAGE_LABEL,
                    "compilations": 5,
                }
            ]
            assert body["totals"]["compiler_versions"] == [
                {
                    "compiler": "other",
                    "compiler_version": None,
                    "engine_fingerprint": None,
                    "label": accessibility_service.OTHER_BUCKET_LABEL,
                    "compilations": 5,
                }
            ]
        finally:
            await _cleanup(
                db_session, job_ids=job_ids, user_ids=user_ids, template_ids=template_ids
            )

    async def test_single_hidden_group_triggers_complementary_suppression(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_ids: list[str] = []
        job_ids: list[str] = []
        template_ids: list[str] = []
        try:
            user_id, _ = await _create_user(db_session, user_ids)
            _admin_id, admin_headers = await _create_user(db_session, user_ids, role="admin")
            visible = await _seed_template(db_session, template_ids, "test_tmpl_pdfa11y_visible")
            hidden = await _seed_template(db_session, template_ids, "test_tmpl_pdfa11y_hidden_one")
            for _ in range(5):
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=visible, plan="pro",
                    accessibility=_report(),
                )
            for _ in range(4):
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=hidden, plan="free",
                    accessibility=_report(),
                )

            response = await client.get(ENDPOINT, params=_params(), headers=admin_headers)
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["suppressed"] is True
            assert body["totals"]["compilations"] == 0
            assert body["groups"] == []
            assert body["by_template"] == []
            assert body["by_plan"] == []
            assert body["suppression"]["complementary_suppressed"] is True
            assert body["suppression"]["hidden_groups"] == 1
            assert body["suppression"]["hidden_templates"] == 1
            assert body["suppression"]["hidden_plans"] == 1
            assert "test_tmpl_pdfa11y_visible" not in response.text
            assert "test_tmpl_pdfa11y_hidden_one" not in response.text
            for field in (
                "rows_scanned",
                "joined_finalizations",
                "missing_reports",
                "invalid_reports",
                "missing_or_invalid_reports",
                "invalid_records",
            ):
                assert body["reconciliation"][field] is None
            assert body["reconciliation"]["hidden_by_suppression"] is True
        finally:
            await _cleanup(
                db_session, job_ids=job_ids, user_ids=user_ids, template_ids=template_ids
            )

    async def test_missing_and_invalid_reports_are_counted_separately(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        user_ids: list[str] = []
        job_ids: list[str] = []
        template_ids: list[str] = []
        try:
            user_id, _ = await _create_user(db_session, user_ids)
            _admin_id, admin_headers = await _create_user(db_session, user_ids, role="admin")
            template_id = await _seed_template(db_session, template_ids)
            for _ in range(3):
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=template_id, plan="pro",
                    accessibility=None,
                )
            for _ in range(2):
                await _seed_compile(
                    db_session, user_id, job_ids=job_ids, template_id=template_id, plan="pro",
                    accessibility={"schema_version": 99, "tagged": "maybe"},
                )

            response = await client.get(ENDPOINT, params=_params(), headers=admin_headers)
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["suppressed"] is False
            reconciliation = body["reconciliation"]
            assert reconciliation["missing_reports"] == 3
            assert reconciliation["invalid_reports"] == 2
            assert reconciliation["missing_or_invalid_reports"] == 5
            assert reconciliation["invalid_records"] == 2
            failures = {item["reason"]: item["count"] for item in body["totals"]["failure_reasons"]}
            assert failures["report_missing"] == 3
            assert failures["report_invalid"] == 2
        finally:
            await _cleanup(
                db_session, job_ids=job_ids, user_ids=user_ids, template_ids=template_ids
            )

    async def test_truncation_keeps_newest_rows(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch
    ):
        user_ids: list[str] = []
        job_ids: list[str] = []
        template_ids: list[str] = []
        try:
            monkeypatch.setattr(accessibility_service, "MAX_ROWS", 2)
            monkeypatch.setattr(accessibility_service, "MIN_GROUP_COMPILATIONS", 1)
            user_id, _ = await _create_user(db_session, user_ids)
            _admin_id, admin_headers = await _create_user(db_session, user_ids, role="admin")
            template_id = await _seed_template(db_session, template_ids)
            for day, tagged in ((1, "no"), (2, "unknown"), (3, "yes")):
                await _seed_compile(
                    db_session,
                    user_id,
                    job_ids=job_ids,
                    template_id=template_id,
                    plan="pro",
                    created_at=datetime(2035, 1, day, 12, tzinfo=timezone.utc),
                    accessibility=_report(tagged=tagged),
                )

            response = await client.get(
                ENDPOINT,
                params={"start_date": "2035-01-01", "end_date": "2035-01-03"},
                headers=admin_headers,
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["reconciliation"]["rows_truncated"] is True
            assert body["reconciliation"]["rows_scanned"] == 2
            assert body["totals"]["compilations"] == 2
            # Newest two rows (Jan 3 tagged yes, Jan 2 tagged unknown) are kept.
            assert body["totals"]["tagged"]["yes"] == 1
            assert body["totals"]["tagged"]["unknown"] == 1
            assert body["totals"]["tagged"]["no"] == 0
        finally:
            await _cleanup(
                db_session, job_ids=job_ids, user_ids=user_ids, template_ids=template_ids
            )


def test_accessibility_report_parser_allowlists_tagging_fields_and_4096_bound() -> None:
    legacy = accessibility_service._parse_accessibility_report(_report())
    assert legacy is not None
    assert legacy["tagging_status"] == "not_requested"
    assert legacy["tagging_fallback_reason"] is None
    assert legacy["validator_flavour"] is None

    applied = accessibility_service._parse_accessibility_report(
        _report(
            tagging_status="applied",
            validator="verapdf",
            validator_flavour="ua2",
            pdfua_status="pass",
        )
    )
    assert applied is not None
    assert applied["tagging_status"] == "applied"
    assert applied["validator_flavour"] == "ua2"
    assert len(json.dumps(applied)) <= 4096

    downgraded = accessibility_service._parse_accessibility_report(
        _report(
            tagged="no",
            structure_tree="missing",
            tagging_status="applied",
            validator="none",
            validator_flavour="ua2",
            pdfua_status="not_validated",
        )
    )
    assert downgraded is not None
    assert downgraded["tagging_status"] == "fallback"
    assert downgraded["tagging_fallback_reason"] == "untagged_output"
    assert downgraded["validator_flavour"] is None

    secret = "raw fallback secret document marker 2149"
    rejected_reason = accessibility_service._parse_accessibility_report(
        _report(
            tagging_status="fallback",
            tagging_fallback_reason=secret,
            tag="secret_document_marker_2149",
        )
    )
    assert rejected_reason is not None
    assert rejected_reason["tagging_status"] == "fallback"
    assert rejected_reason["tagging_fallback_reason"] == "verification_failed"
    assert secret not in json.dumps(rejected_reason)
    assert "secret_document_marker_2149" not in json.dumps(rejected_reason)

    forced_not_requested = accessibility_service._parse_accessibility_report(
        _report(tagging_status="not_requested", tagging_fallback_reason="feature_disabled")
    )
    assert forced_not_requested is not None
    assert forced_not_requested["tagging_fallback_reason"] is None

    oversized = json.dumps(_report(tagging_status="applied", padding="x" * 5000))
    assert accessibility_service._parse_accessibility_report(oversized) is None


def test_pdf_accessibility_migration_0115_is_bounded_and_links_to_0114() -> None:
    path = BACKEND / "alembic" / "versions" / "0115_pdf_accessibility_status.py"
    assert path.is_file()
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assignments = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                try:
                    assignments[target.id] = ast.literal_eval(node.value)
                except ValueError:
                    continue
    assert assignments["revision"] == "0115_pdf_accessibility_status"
    assert assignments["down_revision"] == "0114_tenant_branding_updated_at"
    assert "def upgrade" in source and "def downgrade" in source
    assert '"pdf_accessibility"' in source
    assert "JSONB" in source
    assert "ck_compilations_pdf_accessibility_bounded" in source
    assert "octet_length(pdf_accessibility::text) <= 4096" in source
    assert b"\r\n" not in path.read_bytes()


def test_durable_model_and_service_use_compilation_column_not_finalization_payload() -> None:
    models_source = (BACKEND / "app" / "database" / "models.py").read_text(encoding="utf-8")
    assert "pdf_accessibility: Mapped[Optional[Dict]]" in models_source
    assert "ck_compilations_pdf_accessibility_bounded" in models_source
    service_source = (BACKEND / "app" / "services" / "admin_pdf_accessibility_service.py").read_text(
        encoding="utf-8"
    )
    assert "Compilation.pdf_accessibility" in service_source
    assert "JobFinalization" not in service_source
    assert "result_payload" not in service_source.split('"""', 2)[2]
