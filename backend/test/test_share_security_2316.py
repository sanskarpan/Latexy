"""Regression coverage for audit SEC-D01/D02/D03 (issue #2316).

- SEC-D01: a share PDF URL must not outlive revocation by more than 60 s.
- SEC-D02: collaborator responses never expose the owner's share capability,
  and removing a collaborator rotates a previously disclosed link.
- SEC-D03: cross-user job/comment probes are indistinguishable from missing
  resources (uniform 404).
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.redis import get_redis_client

_LATEX = r"\documentclass{article}\begin{document}Hello\end{document}"


async def _create_resume(
    client: AsyncClient, auth_headers: dict, title: str = "Security 2316"
) -> dict:
    response = await client.post(
        "/resumes/",
        headers=auth_headers,
        json={"title": title, "latex_content": _LATEX},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _user_id(db: AsyncSession, auth_headers: dict) -> str:
    token = auth_headers["Authorization"].removeprefix("Bearer ")
    return await db.scalar(
        text('SELECT "userId" FROM session WHERE token = :token'),
        {"token": token},
    )


async def _add_personal_collaborator(
    db: AsyncSession,
    resume_id: str,
    owner_headers: dict,
    collaborator_headers: dict,
    role: str = "viewer",
) -> str:
    collaborator_id = await _user_id(db, collaborator_headers)
    await db.execute(
        text(
            "INSERT INTO resume_collaborators "
            "(resume_id, user_id, role, invited_by) "
            "VALUES (:resume_id, :user_id, :role, :invited_by)"
        ),
        {
            "resume_id": resume_id,
            "user_id": collaborator_id,
            "role": role,
            "invited_by": await _user_id(db, owner_headers),
        },
    )
    await db.commit()
    return collaborator_id


async def _insert_completed_compilation(
    db: AsyncSession, resume_id: str, pdf_path: str
) -> str:
    job_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO compilations (id, resume_id, job_id, status, pdf_path) "
            "VALUES (:id, :rid, :jid, 'completed', :pdf_path)"
        ),
        {
            "id": str(uuid.uuid4()),
            "rid": resume_id,
            "jid": job_id,
            "pdf_path": pdf_path,
        },
    )
    await db.commit()
    return job_id


@pytest.mark.asyncio
class TestSharePdfRevocation:
    """SEC-D01: presigned share PDFs are capped at the revocation SLO."""

    async def test_share_pdf_presign_ttl_within_revocation_slo(
        self,
        client: AsyncClient,
        auth_headers: dict,
        db_session: AsyncSession,
    ):
        resume = await _create_resume(client, auth_headers, "TTL Cap")
        pdf_key = f"compilations/{uuid.uuid4()}/accepted.pdf"
        await _insert_completed_compilation(db_session, resume["id"], pdf_key)
        share = await client.post(
            f"/resumes/{resume['id']}/share", headers=auth_headers
        )
        assert share.status_code == 200, share.text
        token = share.json()["share_token"]

        with patch(
            "app.services.storage_service.generate_presigned_url",
            return_value="https://storage.example/share.pdf",
        ) as presign:
            published = await client.get(f"/share/{token}")

        assert published.status_code == 200, published.text
        assert published.json()["pdf_url"] == "https://storage.example/share.pdf"
        presign.assert_called_once_with(
            pdf_key, ttl=settings.SHARE_PDF_URL_TTL_SECONDS
        )
        assert settings.SHARE_PDF_URL_TTL_SECONDS <= 60

    async def test_revoked_token_cannot_mint_another_share_pdf_url(
        self,
        client: AsyncClient,
        auth_headers: dict,
        db_session: AsyncSession,
    ):
        resume = await _create_resume(client, auth_headers, "Revoked URL")
        pdf_key = f"compilations/{uuid.uuid4()}/accepted.pdf"
        await _insert_completed_compilation(db_session, resume["id"], pdf_key)
        share = await client.post(
            f"/resumes/{resume['id']}/share", headers=auth_headers
        )
        token = share.json()["share_token"]

        revoked = await client.delete(
            f"/resumes/{resume['id']}/share", headers=auth_headers
        )
        assert revoked.status_code == 204

        with patch(
            "app.services.storage_service.generate_presigned_url",
            return_value="https://storage.example/should-not-be-minted.pdf",
        ) as presign:
            after = await client.get(f"/share/{token}")

        assert after.status_code == 404
        presign.assert_not_called()


@pytest.mark.asyncio
class TestCollaboratorShareDisclosure:
    """SEC-D02: owner share capability never reaches a collaborator."""

    @pytest.mark.parametrize("role", ["viewer", "commenter", "editor"])
    async def test_collaborator_response_strips_share_fields(
        self,
        role: str,
        client: AsyncClient,
        auth_headers: dict,
        auth_headers2: dict,
        db_session: AsyncSession,
    ):
        resume = await _create_resume(client, auth_headers, f"Collaborator {role}")
        share = await client.post(
            f"/resumes/{resume['id']}/share",
            headers=auth_headers,
            json={"review_comments": True},
        )
        assert share.status_code == 200, share.text
        token = share.json()["share_token"]
        await _add_personal_collaborator(
            db_session, resume["id"], auth_headers, auth_headers2, role
        )

        owner_view = await client.get(
            f"/resumes/{resume['id']}", headers=auth_headers
        )
        collaborator_view = await client.get(
            f"/resumes/{resume['id']}", headers=auth_headers2
        )

        assert owner_view.status_code == 200
        assert owner_view.json()["share_token"] == token
        assert owner_view.json()["share_url"].endswith(f"/r/{token}")
        assert owner_view.json()["share_review_comments"] is True

        assert collaborator_view.status_code == 200
        body = collaborator_view.json()
        assert body["access_role"] == role
        assert body["latex_content"] == _LATEX
        assert body["share_token"] is None
        assert body["share_url"] is None
        assert body["share_anonymous"] is False
        assert body["share_review_comments"] is False
        assert token not in collaborator_view.text

    async def test_removing_collaborator_rotates_disclosed_share_token(
        self,
        client: AsyncClient,
        auth_headers: dict,
        auth_headers2: dict,
        db_session: AsyncSession,
    ):
        resume = await _create_resume(client, auth_headers, "Removal Rotation")
        pdf_key = f"compilations/{uuid.uuid4()}/accepted.pdf"
        await _insert_completed_compilation(db_session, resume["id"], pdf_key)
        share = await client.post(
            f"/resumes/{resume['id']}/share", headers=auth_headers
        )
        old_token = share.json()["share_token"]
        collaborator_id = await _add_personal_collaborator(
            db_session, resume["id"], auth_headers, auth_headers2, "viewer"
        )

        # The collaborator could have copied the link before removal.
        leaked = await client.get(f"/share/{old_token}")
        assert leaked.status_code == 200, leaked.text

        removed = await client.delete(
            f"/resumes/{resume['id']}/collaborators/{collaborator_id}",
            headers=auth_headers,
        )
        assert removed.status_code == 204, removed.text

        owner_view = await client.get(
            f"/resumes/{resume['id']}", headers=auth_headers
        )
        new_token = owner_view.json()["share_token"]
        assert new_token is not None
        assert new_token != old_token

        stale = await client.get(f"/share/{old_token}")
        assert stale.status_code == 404

        with patch(
            "app.services.storage_service.generate_presigned_url",
            return_value="https://storage.example/rotated.pdf",
        ):
            live = await client.get(f"/share/{new_token}")
        assert live.status_code == 200, live.text


@pytest.mark.asyncio
class TestNonDisclosingAccessDenials:
    """SEC-D03: foreign and missing objects are indistinguishable."""

    async def test_cross_user_job_probes_are_uniform_404(
        self,
        client: AsyncClient,
        auth_headers: dict,
        auth_headers2: dict,
        db_session: AsyncSession,
    ):
        owner_id = await _user_id(db_session, auth_headers)
        job_id = str(uuid.uuid4())
        missing_id = str(uuid.uuid4())
        redis = await get_redis_client()
        keys = [
            f"latexy:job:{job_id}:meta",
            f"latexy:job:{job_id}:state",
        ]
        await redis.set(
            keys[0],
            json.dumps({"job_id": job_id, "user_id": owner_id}),
            ex=300,
        )
        await redis.set(
            keys[1],
            json.dumps({"status": "queued"}),
            ex=300,
        )
        try:
            for suffix in ("state", "result", "stream"):
                foreign = await client.get(
                    f"/jobs/{job_id}/{suffix}", headers=auth_headers2
                )
                missing = await client.get(
                    f"/jobs/{missing_id}/{suffix}", headers=auth_headers2
                )
                anonymous = await client.get(f"/jobs/{job_id}/{suffix}")

                assert foreign.status_code == 404, foreign.text
                assert missing.status_code == 404, missing.text
                assert anonymous.status_code == 404, anonymous.text
                assert foreign.json()["detail"] == "Job not found"
                assert missing.json()["detail"] == "Job not found"

            foreign_cancel = await client.delete(
                f"/jobs/{job_id}", headers=auth_headers2
            )
            missing_cancel = await client.delete(
                f"/jobs/{missing_id}", headers=auth_headers2
            )
            assert foreign_cancel.status_code == 404
            assert missing_cancel.status_code == 404
            assert foreign_cancel.json()["detail"] == "Job not found"
            assert missing_cancel.json()["detail"] == "Job not found"
            assert await redis.get(f"latexy:job:{job_id}:cancel") is None
        finally:
            await redis.delete(*keys)

    async def test_cross_user_comment_probes_are_uniform_404(
        self,
        client: AsyncClient,
        auth_headers: dict,
        auth_headers2: dict,
    ):
        resume = await _create_resume(client, auth_headers, "Comment Oracle")
        comment = await client.post(
            f"/resumes/{resume['id']}/comments",
            headers=auth_headers,
            json={"content": "owner comment"},
        )
        assert comment.status_code == 201, comment.text
        comment_id = comment.json()["id"]
        missing_resume_id = str(uuid.uuid4())
        missing_comment_id = str(uuid.uuid4())

        foreign_list = await client.get(
            f"/resumes/{resume['id']}/comments", headers=auth_headers2
        )
        missing_list = await client.get(
            f"/resumes/{missing_resume_id}/comments", headers=auth_headers2
        )
        assert foreign_list.status_code == missing_list.status_code == 404
        assert foreign_list.json()["detail"] == missing_list.json()["detail"]

        foreign_post = await client.post(
            f"/resumes/{resume['id']}/comments",
            headers=auth_headers2,
            json={"content": "intrusion"},
        )
        missing_post = await client.post(
            f"/resumes/{missing_resume_id}/comments",
            headers=auth_headers2,
            json={"content": "intrusion"},
        )
        assert foreign_post.status_code == missing_post.status_code == 404
        assert foreign_post.json()["detail"] == missing_post.json()["detail"]

        foreign_patch = await client.patch(
            f"/resumes/{resume['id']}/comments/{comment_id}",
            headers=auth_headers2,
            json={"content": "hijacked"},
        )
        missing_patch = await client.patch(
            f"/resumes/{resume['id']}/comments/{missing_comment_id}",
            headers=auth_headers2,
            json={"content": "hijacked"},
        )
        assert foreign_patch.status_code == missing_patch.status_code == 404
        assert foreign_patch.json()["detail"] == missing_patch.json()["detail"]

        foreign_delete = await client.delete(
            f"/resumes/{resume['id']}/comments/{comment_id}",
            headers=auth_headers2,
        )
        missing_delete = await client.delete(
            f"/resumes/{resume['id']}/comments/{missing_comment_id}",
            headers=auth_headers2,
        )
        assert foreign_delete.status_code == missing_delete.status_code == 404
        assert foreign_delete.json()["detail"] == missing_delete.json()["detail"]

        owner_list = await client.get(
            f"/resumes/{resume['id']}/comments", headers=auth_headers
        )
        assert owner_list.status_code == 200
        assert [item["id"] for item in owner_list.json()] == [comment_id]
