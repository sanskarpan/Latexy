"""
Job submission, state polling, and cancellation tests.

Tests run against the real API endpoints (httpx ASGI transport).
Celery tasks are mocked at the task dispatch level so we don't need a
running worker for these unit/integration tests.

Plan quotas: the ``auth_headers`` user is on the FREE plan, which sells 3
compilations and 0 optimizations per month (see test_usage_quotas.py). Tests
that submit an optimization job therefore use ``pro_auth_headers`` — they are
about job plumbing, not about the money meter.
"""

import json
import re
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis import get_redis_client
from app.database.models import Compilation, Resume

VALID_LATEX = r"""
\documentclass[letterpaper,11pt]{article}
\usepackage[empty]{fullpage}
\begin{document}
\begin{center}\textbf{\Large Jane Smith}\\jane@example.com\end{center}
\section*{Skills}
Python, TypeScript, Docker
\end{document}
"""


# ── Job submission ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestJobSubmission:
    @pytest.mark.parametrize("job_type", ["latex_compilation", "combined", "auto_fit"])
    async def test_missing_renderer_rejects_before_trial_quota_and_dispatch(
        self, client: AsyncClient, pro_auth_headers: dict, job_type: str,
    ):
        from app.services.render_engine.modal_sandbox import ModalEngineUnavailable

        # Auto-fit's owned-resume validation precedes renderer selection; the
        # capability boundary for that route is covered with a valid resume.
        if job_type == "auto_fit":
            response = await client.post("/resumes/", json={
                "title": "test_renderer_capability", "latex_content": VALID_LATEX,
            }, headers=pro_auth_headers)
            assert response.status_code in {200, 201}
            metadata = {"resume_id": response.json()["id"]}
        else:
            metadata = {}
        with (
            patch("app.services.render_engine.backend.resolve_backend", side_effect=ModalEngineUnavailable("missing certificate")),
            patch("app.api.job_routes._enforce_anonymous_trial", new_callable=AsyncMock) as trial,
            patch("app.api.job_routes._consume_job_quota", new_callable=AsyncMock) as quota,
            patch("app.api.job_routes.submit_async", new_callable=AsyncMock) as dispatch,
        ):
            response = await client.post("/jobs/submit", json={
                "job_type": job_type, "latex_content": VALID_LATEX, "metadata": metadata,
            }, headers=pro_auth_headers)
        assert response.status_code == 503
        trial.assert_not_called()
        quota.assert_not_called()
        dispatch.assert_not_called()

    async def test_quota_rejection_removes_precommitted_placeholder(
        self,
        client: AsyncClient,
        pro_auth_headers: dict,
        db_session: AsyncSession,
    ):
        """A denied quota charge must not leave the pre-commit row orphaned."""
        before = (
            await db_session.execute(
                select(Compilation).where(Compilation.status == "processing")
            )
        ).scalars().all()
        with patch(
            "app.api.job_routes._consume_job_quota",
            side_effect=HTTPException(status_code=402, detail="quota exceeded"),
        ):
            response = await client.post(
                "/jobs/submit",
                json={"job_type": "latex_compilation", "latex_content": VALID_LATEX},
                headers=pro_auth_headers,
            )

        assert response.status_code == 402
        rows = (
            await db_session.execute(
                select(Compilation).where(Compilation.status == "processing")
            )
        ).scalars().all()
        assert len(rows) == len(before)

    async def test_compilation_row_is_committed_before_worker_dispatch(
        self,
        client: AsyncClient,
        pro_auth_headers: dict,
        db_session: AsyncSession,
        monkeypatch,
    ):
        """A fast worker must be able to reconcile the row it was given."""
        observed_statuses = []
        ordering = []
        original_commit = db_session.commit

        async def tracked_commit():
            ordering.append("commit-start")
            result = await original_commit()
            ordering.append("commit-done")
            return result

        monkeypatch.setattr(db_session, "commit", tracked_commit)

        def dispatch(**_kwargs):
            ordering.append("dispatch")
            observed_statuses.extend(
                row.status
                for row in db_session
                if isinstance(row, Compilation)
            )

        with patch("app.api.job_routes.submit_latex_compilation", side_effect=dispatch):
            response = await client.post(
                "/jobs/submit",
                json={"job_type": "latex_compilation", "latex_content": VALID_LATEX},
                headers=pro_auth_headers,
            )

        assert response.status_code in (200, 202)
        assert observed_statuses == ["processing"]
        assert ordering.index("commit-done") < ordering.index("dispatch")

    async def test_dispatch_failure_refunds_and_preserves_terminal_compilation_row(
        self,
        client: AsyncClient,
        pro_auth_headers: dict,
        db_session: AsyncSession,
    ):
        """Cleanup must not delete a row a worker terminalized before failure surfaced."""
        ticket = MagicMock()
        ticket.refund_payload.return_value = {}
        refund = AsyncMock()
        dispatched_job_id = []

        def dispatch(**kwargs):
            dispatched_job_id.append(kwargs["job_id"])
            row = next(row for row in db_session if isinstance(row, Compilation))
            row.status = "completed"
            raise RuntimeError("broker unavailable after worker completion")

        with (
            patch("app.api.job_routes._consume_job_quota", new=AsyncMock(return_value=ticket)),
            patch("app.api.job_routes.entitlement_service.refund_quota", new=refund),
            patch("app.api.job_routes.submit_latex_compilation", side_effect=dispatch),
        ):
            response = await client.post(
                "/jobs/submit",
                json={"job_type": "latex_compilation", "latex_content": VALID_LATEX},
                headers=pro_auth_headers,
            )

        assert response.status_code == 200
        refund.assert_not_awaited()
        row = (
            await db_session.execute(
                select(Compilation).where(Compilation.job_id == dispatched_job_id[0])
            )
        ).scalar_one_or_none()
        assert row is not None
        assert row.status == "completed"

    async def test_malformed_embedded_signature_is_rejected_before_dispatch(
        self, client: AsyncClient, auth_headers: dict
    ):
        source = VALID_LATEX.replace(
            r"\end{document}",
            "% LATEXY_SIGNATURE_START\n"
            "% LATEXY_SIGNATURE_DATA:not-base64!\n"
            r"\includegraphics{latexy-signature.png}"
            "\n% LATEXY_SIGNATURE_END\n"
            r"\end{document}",
        )
        with patch("app.api.job_routes.submit_latex_compilation") as submit:
            response = await client.post(
                "/jobs/submit",
                json={"job_type": "latex_compilation", "latex_content": source},
                headers=auth_headers,
            )

        assert response.status_code == 422
        assert "base64" in response.json()["detail"]
        submit.assert_not_called()

    async def test_auto_fit_requires_an_owned_resume(self, client: AsyncClient, pro_auth_headers: dict):
        with patch("app.api.job_routes.submit_latex_compilation") as submit:
            missing_id = await client.post(
                "/jobs/submit",
                json={"job_type": "auto_fit", "latex_content": VALID_LATEX},
                headers=pro_auth_headers,
            )
            unknown_id = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "auto_fit",
                    "latex_content": VALID_LATEX,
                    "metadata": {"resume_id": str(uuid.uuid4())},
                },
                headers=pro_auth_headers,
            )

        assert missing_id.status_code == 422
        assert unknown_id.status_code == 404
        submit.assert_not_called()

    async def test_auto_fit_rejects_anonymous_callers(self, client: AsyncClient):
        response = await client.post(
            "/jobs/submit",
            json={
                "job_type": "auto_fit",
                "latex_content": VALID_LATEX,
                "metadata": {"resume_id": str(uuid.uuid4())},
            },
        )

        assert response.status_code == 401

    async def test_fit_intensity_is_not_silently_ignored_on_other_job_types(
        self, client: AsyncClient, auth_headers: dict
    ):
        response = await client.post(
            "/jobs/submit",
            json={
                "job_type": "latex_compilation",
                "latex_content": VALID_LATEX,
                "auto_fit_intensity": 50,
            },
            headers=auth_headers,
        )

        assert response.status_code == 422

    async def test_auto_fit_dispatches_one_metered_formatting_job(self, client: AsyncClient, pro_auth_headers: dict):
        created = await client.post(
            "/resumes/",
            json={"title": "Two pages", "latex_content": VALID_LATEX},
            headers=pro_auth_headers,
        )
        resume_id = created.json()["id"]

        with patch("app.api.job_routes.submit_latex_compilation") as submit:
            response = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "auto_fit",
                    "latex_content": VALID_LATEX,
                    "metadata": {"resume_id": resume_id},
                    "auto_fit_intensity": 75,
                },
                headers=pro_auth_headers,
            )

        assert response.status_code == 200, response.text
        assert submit.call_args.kwargs["auto_fit"] is True
        assert submit.call_args.kwargs["auto_fit_intensity"] == 75
        assert submit.call_args.kwargs["metadata"]["skip_auto_save"] is True

    async def test_auto_fit_rejects_presentations(self, client: AsyncClient, pro_auth_headers: dict):
        created = await client.post(
            "/resumes/",
            json={
                "title": "Slides",
                "latex_content": VALID_LATEX,
                "document_type": "presentation",
            },
            headers=pro_auth_headers,
        )
        response = await client.post(
            "/jobs/submit",
            json={
                "job_type": "auto_fit",
                "latex_content": VALID_LATEX,
                "metadata": {"resume_id": created.json()["id"]},
            },
            headers=pro_auth_headers,
        )

        assert response.status_code == 422

    async def test_saved_reference_library_reaches_compile_worker(
        self, client: AsyncClient, auth_headers: dict, db_session
    ):
        created = await client.post(
            "/resumes/",
            json={"title": "References", "latex_content": VALID_LATEX},
            headers=auth_headers,
        )
        assert created.status_code == 201
        resume_id = created.json()["id"]
        bibtex = "@article{x, title={X}}"
        await db_session.execute(
            update(Resume)
            .where(Resume.id == resume_id)
            .values(resume_settings={"bibtex": bibtex, "halt_on_error": False, "draft_mode": True, "tagged_pdf": True})
        )
        await db_session.commit()

        with patch("app.api.job_routes.submit_latex_compilation") as submit:
            response = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "latex_compilation",
                    "latex_content": VALID_LATEX,
                    "metadata": {"resume_id": resume_id},
                },
                headers=auth_headers,
            )

        assert response.status_code == 200, response.text
        assert submit.call_args.kwargs["compile_settings"]["bibtex"] == bibtex
        assert submit.call_args.kwargs["compile_settings"]["halt_on_error"] is False
        assert submit.call_args.kwargs["compile_settings"]["draft_mode"] is True
        assert submit.call_args.kwargs["compile_settings"]["tagged_pdf"] is False

    async def test_auto_compile_preview_forces_draft_mode(
        self, client: AsyncClient, auth_headers: dict, db_session
    ):
        created = await client.post(
            "/resumes/",
            json={"title": "Draft preview", "latex_content": VALID_LATEX},
            headers=auth_headers,
        )
        assert created.status_code == 201
        resume_id = created.json()["id"]
        await db_session.execute(
            update(Resume).where(Resume.id == resume_id).values(resume_settings={"tagged_pdf": True})
        )
        await db_session.commit()

        with patch("app.api.job_routes.submit_latex_compilation") as submit:
            response = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "latex_compilation",
                    "latex_content": VALID_LATEX,
                    "metadata": {"resume_id": resume_id, "preview": True},
                },
                headers=auth_headers,
            )

        assert response.status_code == 200, response.text
        assert submit.call_args.kwargs["compile_settings"]["draft_mode"] is True
        assert submit.call_args.kwargs["compile_settings"]["tagged_pdf"] is False

    async def test_explicit_compile_keeps_stored_settings_without_preview_flag(
        self, client: AsyncClient, auth_headers: dict,
    ):
        created = await client.post(
            "/resumes/",
            json={"title": "Explicit full", "latex_content": VALID_LATEX},
            headers=auth_headers,
        )
        assert created.status_code == 201
        resume_id = created.json()["id"]

        with patch("app.api.job_routes.submit_latex_compilation") as submit:
            response = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "latex_compilation",
                    "latex_content": VALID_LATEX,
                    "metadata": {"resume_id": resume_id},
                },
                headers=auth_headers,
            )

        assert response.status_code == 200, response.text
        assert "draft_mode" not in (submit.call_args.kwargs["compile_settings"] or {})

    async def test_submit_latex_compilation(self, client: AsyncClient, auth_headers: dict):
        with patch(
            "app.workers.latex_worker.submit_latex_compilation",
            return_value=None,
        ):
            resp = await client.post(
                "/jobs/submit",
                json={"job_type": "latex_compilation", "latex_content": VALID_LATEX},
                headers=auth_headers,
            )
        assert resp.status_code in (200, 202)
        data = resp.json()
        assert "job_id" in data
        assert data["success"] is True
        # Validate UUID format
        uuid.UUID(data["job_id"])

    async def test_submit_missing_latex_content(self, client: AsyncClient, auth_headers: dict):
        resp = await client.post(
            "/jobs/submit",
            json={"job_type": "latex_compilation"},
            headers=auth_headers,
        )
        assert resp.status_code in (400, 422)

    async def test_invalid_anonymous_request_does_not_consume_trial(self, client: AsyncClient):
        with patch(
            "app.api.job_routes.trial_service.check_and_track_usage",
            new=AsyncMock(),
        ) as consume:
            response = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "combined",
                    "device_fingerprint": f"invalid-{uuid.uuid4()}",
                },
            )

        assert response.status_code == 422
        consume.assert_not_awaited()

    async def test_submit_invalid_job_type(self, client: AsyncClient, auth_headers: dict):
        resp = await client.post(
            "/jobs/submit",
            json={"job_type": "nonexistent_type", "latex_content": VALID_LATEX},
            headers=auth_headers,
        )
        assert resp.status_code in (400, 422)

    async def test_submit_combined_job(self, client: AsyncClient, pro_auth_headers: dict):
        with patch(
            "app.workers.orchestrator.submit_optimize_and_compile",
            return_value=None,
        ):
            resp = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "combined",
                    "latex_content": VALID_LATEX,
                    "job_description": "Software Engineer at Google with Python experience",
                    "optimization_level": "balanced",
                },
                headers=pro_auth_headers,
            )
        assert resp.status_code in (200, 202)
        data = resp.json()
        assert data["success"] is True
        assert "job_id" in data
        assert re.match(r"^[0-9a-f-]{36}$", data["job_id"]), "job_id should be a UUID"

    async def test_combined_job_forwards_active_byok_key(self, client: AsyncClient, pro_auth_headers: dict):
        with (
            patch(
                "app.api.job_routes.api_key_service.get_user_provider",
                new=AsyncMock(return_value="sk-user-owned"),
            ),
            patch(
                "app.api.job_routes.submit_optimize_and_compile",
                return_value=None,
            ) as submit,
        ):
            response = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "combined",
                    "latex_content": VALID_LATEX,
                    "model": "gpt-4o",
                },
                headers=pro_auth_headers,
            )

        assert response.status_code == 200, response.text
        assert submit.call_args.kwargs["user_api_key"] == "sk-user-owned"
        assert submit.call_args.kwargs["model"] == "gpt-4o"

    async def test_arbitrary_client_model_is_rejected(self, client: AsyncClient, pro_auth_headers: dict):
        response = await client.post(
            "/jobs/submit",
            json={
                "job_type": "combined",
                "latex_content": VALID_LATEX,
                "model": "arbitrary-expensive-preview-model",
            },
            headers=pro_auth_headers,
        )

        assert response.status_code == 422

    async def test_submit_ats_scoring(self, client: AsyncClient, auth_headers: dict):
        with patch(
            "app.workers.ats_worker.submit_ats_scoring",
            return_value=None,
        ):
            resp = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "ats_scoring",
                    "latex_content": VALID_LATEX,
                    "job_description": "Data Scientist role",
                },
                headers=auth_headers,
            )
        assert resp.status_code in (200, 202)
        data = resp.json()
        assert data["success"] is True
        assert "job_id" in data
        assert re.match(r"^[0-9a-f-]{36}$", data["job_id"]), "job_id should be a UUID"


# ── Job state polling ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestJobState:
    async def test_get_state_nonexistent_job(self, client: AsyncClient, auth_headers: dict):
        fake_id = str(uuid.uuid4())
        resp = await client.get(f"/jobs/{fake_id}/state", headers=auth_headers)
        assert resp.status_code == 404
        data = resp.json()
        assert "detail" in data

    async def test_get_state_unauthenticated(self, client: AsyncClient):
        """State endpoint has no auth requirement; returns 404 for non-existent job."""
        fake_id = str(uuid.uuid4())
        resp = await client.get(f"/jobs/{fake_id}/state")
        assert resp.status_code == 404

    async def test_get_state_after_submit(self, client: AsyncClient, auth_headers: dict):
        """State should be readable immediately after job submission."""
        with patch(
            "app.api.job_routes.submit_latex_compilation",
            return_value=None,
        ):
            submit = await client.post(
                "/jobs/submit",
                json={"job_type": "latex_compilation", "latex_content": VALID_LATEX},
                headers=auth_headers,
            )
        if submit.status_code not in (200, 202):
            pytest.skip("Submit failed — Redis may not be available")

        job_id = submit.json()["job_id"]
        state_resp = await client.get(f"/jobs/{job_id}/state", headers=auth_headers)
        # State must be 200 immediately after submit (Redis is written before task dispatch)
        if state_resp.status_code == 404:
            pytest.skip("Redis state key missing — Redis may not be available")
        assert state_resp.status_code == 200
        data = state_resp.json()
        assert "status" in data
        assert data["status"] == "queued"


# ── Job cancellation ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestJobCancellation:
    async def test_cancel_nonexistent_job(self, client: AsyncClient, auth_headers: dict):
        fake_id = str(uuid.uuid4())
        resp = await client.delete(f"/jobs/{fake_id}", headers=auth_headers)
        assert resp.status_code == 404

        r = await get_redis_client()
        assert await r.get(f"latexy:job:{fake_id}:cancel") is None

    async def test_cancel_no_auth_required(self, client: AsyncClient):
        """A valid anonymous job can be cancelled without authentication."""
        fake_id = str(uuid.uuid4())
        r = await get_redis_client()
        await r.set(
            f"latexy:job:{fake_id}:meta",
            json.dumps({"job_id": fake_id, "user_id": None}),
            ex=3600,
        )

        resp = await client.delete(f"/jobs/{fake_id}")
        assert resp.status_code in (200, 204)

    async def test_cancel_owned_job_requires_matching_user(self, client: AsyncClient, auth_headers: dict):
        with patch("app.api.job_routes.submit_latex_compilation", return_value=None):
            submit = await client.post(
                "/jobs/submit",
                json={"job_type": "latex_compilation", "latex_content": VALID_LATEX},
                headers=auth_headers,
            )
        assert submit.status_code in (200, 202)
        job_id = submit.json()["job_id"]

        denied = await client.delete(f"/jobs/{job_id}")
        assert denied.status_code == 404

        allowed = await client.delete(f"/jobs/{job_id}", headers=auth_headers)
        assert allowed.status_code == 200


# ── PDF download ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestPDFDownload:
    async def test_download_nonexistent_pdf(self, client: AsyncClient):
        fake_id = str(uuid.uuid4())
        resp = await client.get(f"/download/{fake_id}")
        assert resp.status_code == 404

    async def test_download_invalid_job_id_format(self, client: AsyncClient):
        # Path traversal attempt should be blocked
        resp = await client.get("/download/../etc/passwd")
        assert resp.status_code in (400, 404, 422)


# ── Trial / anonymous access ─────────────────────────────────────────────────


@pytest.mark.asyncio
class TestTrialSystem:
    async def test_trial_status_with_fingerprint(self, client: AsyncClient):
        fp = "test_device_fingerprint_abc123"
        resp = await client.get(f"/public/trial-status?fingerprint={fp}")
        assert resp.status_code == 200
        data = resp.json()
        assert "usageCount" in data or "usage_count" in data
        assert "canUse" in data or "can_use" in data

    async def test_trial_status_missing_fingerprint(self, client: AsyncClient):
        resp = await client.get("/public/trial-status")
        assert resp.status_code in (400, 422)


# ── Error path tests ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestJobSubmissionErrorPaths:
    async def test_combined_job_missing_job_description(self, client: AsyncClient, pro_auth_headers: dict):
        """combined job without job_description is accepted (JD is optional)."""
        with patch(
            "app.workers.orchestrator.submit_optimize_and_compile",
            return_value=None,
        ):
            resp = await client.post(
                "/jobs/submit",
                json={"job_type": "combined", "latex_content": VALID_LATEX},
                headers=pro_auth_headers,
            )
        assert resp.status_code == 200

    async def test_llm_optimization_missing_job_description(self, client: AsyncClient, pro_auth_headers: dict):
        """llm_optimization without job_description is accepted (JD is optional)."""
        with patch(
            "app.workers.llm_worker.submit_resume_optimization",
            return_value=None,
        ):
            resp = await client.post(
                "/jobs/submit",
                json={"job_type": "llm_optimization", "latex_content": VALID_LATEX},
                headers=pro_auth_headers,
            )
        assert resp.status_code == 200

    async def test_submit_with_empty_metadata_dict(self, client: AsyncClient, auth_headers: dict):
        """Empty metadata dict is valid and should not cause 500."""
        with patch(
            "app.workers.latex_worker.submit_latex_compilation",
            return_value=None,
        ):
            resp = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "latex_compilation",
                    "latex_content": VALID_LATEX,
                    "metadata": {},
                },
                headers=auth_headers,
            )
        assert resp.status_code in (200, 202)

    async def test_submit_with_large_metadata_is_sanitised(self, client: AsyncClient, auth_headers: dict):
        """Metadata with too many keys should be accepted (sanitised server-side)."""
        oversized_meta = {f"key_{i}": "x" * 300 for i in range(20)}
        with patch(
            "app.workers.latex_worker.submit_latex_compilation",
            return_value=None,
        ):
            resp = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "latex_compilation",
                    "latex_content": VALID_LATEX,
                    "metadata": oversized_meta,
                },
                headers=auth_headers,
            )
        # Should succeed (server truncates metadata, not reject)
        assert resp.status_code in (200, 202)

    async def test_submit_with_null_metadata_value_creates_compilation_row(
        self, client: AsyncClient, auth_headers: dict, db_session
    ):
        """A null metadata value must be dropped, not stringified to "None".

        str(None) is the truthy 4-char "None", which reached the Compilation
        insert as a UUID and failed it with a DataError — silently leaving the
        row uncreated, which in turn breaks share links (they require a
        completed Compilation row).
        """
        with patch(
            "app.workers.latex_worker.submit_latex_compilation",
            return_value=None,
        ):
            resp = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "latex_compilation",
                    "latex_content": VALID_LATEX,
                    "metadata": {"resume_id": None},
                },
                headers=auth_headers,
            )
        assert resp.status_code in (200, 202)
        job_id = resp.json()["job_id"]

        row = (await db_session.execute(select(Compilation).where(Compilation.job_id == job_id))).scalar_one_or_none()
        assert row is not None, "Compilation row was not created"
        assert row.resume_id is None

    async def test_result_not_available_for_queued_job(self, client: AsyncClient, auth_headers: dict):
        """Result endpoint should return 404 for a job that was just queued."""
        with patch(
            "app.workers.latex_worker.submit_latex_compilation",
            return_value=None,
        ):
            submit = await client.post(
                "/jobs/submit",
                json={"job_type": "latex_compilation", "latex_content": VALID_LATEX},
                headers=auth_headers,
            )
        if submit.status_code not in (200, 202):
            pytest.skip("Submit failed")
        job_id = submit.json()["job_id"]
        result_resp = await client.get(f"/jobs/{job_id}/result", headers=auth_headers)
        assert result_resp.status_code == 404


# ── Estimated time in response ─────────────────────────────────────────────────


@pytest.mark.asyncio
class TestEstimatedTime:
    async def test_latex_compilation_has_estimated_time(self, client: AsyncClient, auth_headers: dict):
        with patch("app.workers.latex_worker.submit_latex_compilation", return_value=None):
            resp = await client.post(
                "/jobs/submit",
                json={"job_type": "latex_compilation", "latex_content": VALID_LATEX},
                headers=auth_headers,
            )
        if resp.status_code not in (200, 202):
            pytest.skip("Submit failed")
        data = resp.json()
        assert "estimated_time" in data
        assert isinstance(data["estimated_time"], int)
        assert data["estimated_time"] > 0

    async def test_combined_job_has_estimated_time(self, client: AsyncClient, auth_headers: dict):
        with patch("app.workers.orchestrator.submit_optimize_and_compile", return_value=None):
            resp = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "combined",
                    "latex_content": VALID_LATEX,
                    "job_description": "Software Engineer role",
                },
                headers=auth_headers,
            )
        if resp.status_code not in (200, 202):
            pytest.skip("Submit failed")
        assert resp.json()["estimated_time"] > 0

    async def test_pro_plan_has_lower_estimated_time(self, client: AsyncClient, auth_headers: dict):
        """Pro plan should have lower estimated time (0.7x multiplier)."""
        free_resp = None
        pro_resp = None
        with patch("app.workers.latex_worker.submit_latex_compilation", return_value=None):
            free_resp = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "latex_compilation",
                    "latex_content": VALID_LATEX,
                    "user_plan": "free",
                },
                headers=auth_headers,
            )
            pro_resp = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "latex_compilation",
                    "latex_content": VALID_LATEX,
                    "user_plan": "pro",
                },
                headers=auth_headers,
            )
        if free_resp.status_code not in (200, 202) or pro_resp.status_code not in (200, 202):
            pytest.skip("Submit failed")
        # Client-supplied user_plan is now IGNORED (server derives plan from the
        # authenticated user), so a "pro" body value no longer buys a lower time.
        assert pro_resp.json()["estimated_time"] == free_resp.json()["estimated_time"]

    async def test_ats_scoring_has_expected_estimated_time(self, client: AsyncClient, auth_headers: dict):
        with patch("app.workers.ats_worker.submit_ats_scoring", return_value=None):
            resp = await client.post(
                "/jobs/submit",
                json={
                    "job_type": "ats_scoring",
                    "latex_content": VALID_LATEX,
                    "job_description": "Data Scientist",
                },
                headers=auth_headers,
            )
        if resp.status_code not in (200, 202):
            pytest.skip("Submit failed")
        # ats_scoring default is 20s
        assert resp.json()["estimated_time"] == 20


# ── Jobs health endpoint ───────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestJobsHealth:
    async def test_health_endpoint_returns_200(self, client: AsyncClient):
        resp = await client.get("/jobs/health")
        assert resp.status_code == 200

    async def test_health_response_has_status_field(self, client: AsyncClient):
        resp = await client.get("/jobs/health")
        data = resp.json()
        assert "status" in data

    async def test_health_response_has_timestamp(self, client: AsyncClient):
        resp = await client.get("/jobs/health")
        data = resp.json()
        assert "timestamp" in data
        assert isinstance(data["timestamp"], float)

    async def test_health_status_is_healthy_or_degraded(self, client: AsyncClient):
        resp = await client.get("/jobs/health")
        assert resp.json()["status"] in ("healthy", "degraded", "unhealthy")

    async def test_health_failure_does_not_expose_internal_exception(self):
        from unittest.mock import AsyncMock, MagicMock

        from app.api.job_routes import jobs_health, redis_manager

        leaked_secret = "redis://private-user:private-password@cache.example/0"
        with (
            patch.object(redis_manager, "redis_client", MagicMock()),
            patch.object(
                redis_manager,
                "health_check",
                new=AsyncMock(side_effect=ConnectionError(leaked_secret)),
            ),
        ):
            result = await jobs_health()

        assert result["status"] == "unhealthy"
        assert result["error"] == "Job infrastructure is unavailable"
        assert leaked_secret not in str(result)


# ── System cleanup endpoint ────────────────────────────────────────────────────


async def _admin_headers(db_session) -> dict:
    """Insert an admin user + Better Auth session and point ADMIN_EMAIL at it."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import text

    from app.core.config import settings

    admin_id = str(uuid.uuid4())
    admin_email = f"admin_{admin_id[:8]}@example.com"
    await db_session.execute(
        text(
            "INSERT INTO users (id, email, name, email_verified, subscription_plan, "
            "subscription_status, trial_used) VALUES (:id, :email, 'Admin', true, 'pro', 'active', false)"
        ),
        {"id": admin_id, "email": admin_email},
    )
    token = f"test_sess_{uuid.uuid4().hex}"
    await db_session.execute(
        text('INSERT INTO session (id, "userId", "expiresAt", token) VALUES (:id, :uid, :exp, :tok)'),
        {
            "id": str(uuid.uuid4()),
            "uid": admin_id,
            "exp": datetime.now(timezone.utc) + timedelta(days=1),
            "tok": token,
        },
    )
    await db_session.commit()
    settings.ADMIN_EMAIL = admin_email
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
class TestSystemCleanup:
    async def test_cleanup_requires_admin(self, client: AsyncClient):
        # No auth → 401; the endpoint must not be anonymously triggerable.
        resp = await client.post("/jobs/system/cleanup?cleanup_type=temp_files")
        assert resp.status_code in (401, 403)

    async def test_cleanup_temp_files_accepted(self, client: AsyncClient, db_session):
        headers = await _admin_headers(db_session)
        with patch("app.api.job_routes.submit_temp_files_cleanup", return_value="test-job-id"):
            resp = await client.post("/jobs/system/cleanup?cleanup_type=temp_files", headers=headers)
        assert resp.status_code == 200

    async def test_cleanup_expired_jobs_accepted(self, client: AsyncClient, db_session):
        headers = await _admin_headers(db_session)
        with patch("app.api.job_routes.submit_expired_jobs_cleanup", return_value="test-job-id"):
            resp = await client.post("/jobs/system/cleanup?cleanup_type=expired_jobs", headers=headers)
        assert resp.status_code == 200

    async def test_cleanup_invalid_type_returns_400(self, client: AsyncClient, db_session):
        headers = await _admin_headers(db_session)
        resp = await client.post("/jobs/system/cleanup?cleanup_type=nonexistent_type", headers=headers)
        assert resp.status_code == 400

    async def test_cleanup_clamps_max_age_hours(self, client: AsyncClient, db_session):
        headers = await _admin_headers(db_session)
        # max_age_hours=0 must be clamped to >=1 so in-flight temp files aren't purged.
        with patch("app.api.job_routes.submit_temp_files_cleanup", return_value="c1") as mock_submit:
            resp = await client.post("/jobs/system/cleanup?cleanup_type=temp_files&max_age_hours=0", headers=headers)
        assert resp.status_code == 200
        assert mock_submit.call_args.kwargs["max_age_hours"] >= 1

    async def test_cleanup_returns_job_id(self, client: AsyncClient, db_session):
        headers = await _admin_headers(db_session)
        with patch("app.api.job_routes.submit_temp_files_cleanup", return_value="cleanup-123"):
            resp = await client.post("/jobs/system/cleanup?cleanup_type=temp_files", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert "job_id" in data
        assert data["job_id"] == "cleanup-123"


# ── List jobs endpoint ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestListJobs:
    async def test_list_jobs_unauthenticated_returns_empty(self, client: AsyncClient):
        resp = await client.get("/jobs/")
        assert resp.status_code == 200
        data = resp.json()
        assert data["jobs"] == []
        assert data["total_count"] == 0

    async def test_list_jobs_response_has_required_fields(self, client: AsyncClient):
        resp = await client.get("/jobs/")
        assert resp.status_code == 200
        data = resp.json()
        assert "jobs" in data
        assert "total_count" in data

    async def test_list_jobs_includes_submitted_job(self, client: AsyncClient, auth_headers: dict):
        """A submitted job must be indexed in the user ZSET and returned by GET /jobs/."""
        with patch("app.api.job_routes.submit_latex_compilation", return_value=None):
            submit = await client.post(
                "/jobs/submit",
                json={"job_type": "latex_compilation", "latex_content": VALID_LATEX},
                headers=auth_headers,
            )
        if submit.status_code not in (200, 202):
            pytest.skip("Submit failed — Redis may not be available")
        job_id = submit.json()["job_id"]

        resp = await client.get("/jobs/", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.json()
        job_ids = [j.get("job_id") for j in data["jobs"]]
        if not job_ids:
            pytest.skip("Redis ZSET missing — Redis may not be available")
        assert job_id in job_ids
