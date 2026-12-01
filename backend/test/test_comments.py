"""
Tests for Feature 74 — Resume Collaboration Comments.

Covers:
  - Author can add comment (personal and workspace-scoped)
  - Author can edit own comment
  - Non-author cannot edit (403)
  - Author can delete own comment
  - Resume owner can resolve any comment
  - Non-member of workspace gets 403 on workspace-scoped comments
  - List returns correct comments filtered by workspace
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

# ── helpers ───────────────────────────────────────────────────────────────────

_LATEX = r"\documentclass{article}\begin{document}Hello\end{document}"


async def _create_resume(client: AsyncClient, headers: dict, title: str = "My Resume") -> dict:
    resp = await client.post("/resumes/", headers=headers, json={"title": title, "latex_content": _LATEX})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _create_workspace(client: AsyncClient, headers: dict, name: str = "Comment WS") -> dict:
    resp = await client.post("/workspaces", headers=headers, json={"name": name})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _share_resume(client: AsyncClient, headers: dict, workspace_id: str, resume_id: str) -> None:
    resp = await client.post(f"/workspaces/{workspace_id}/resumes/{resume_id}", headers=headers)
    assert resp.status_code == 201, resp.text


async def _add_comment(
    client: AsyncClient,
    headers: dict,
    resume_id: str,
    content: str = "Great section!",
    workspace_id: str | None = None,
    line_number: int | None = None,
) -> dict:
    body: dict = {"content": content}
    if workspace_id:
        body["workspace_id"] = workspace_id
    if line_number is not None:
        body["line_number"] = line_number
    resp = await client.post(
        f"/resumes/{resume_id}/comments",
        headers=headers,
        json=body,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _create_member(
    db: AsyncSession, client: AsyncClient, owner_headers: dict, workspace_id: str
) -> tuple[str, str]:
    """Insert a user in DB, invite them to workspace, return (user_id, token)."""
    member_id = str(uuid.uuid4())
    member_email = f"member_{uuid.uuid4().hex[:8]}@example.com"
    await db.execute(
        sa_text(
            "INSERT INTO users (id, email, name, email_verified, subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, 'Member', true, 'team', 'active', false) ON CONFLICT (id) DO NOTHING"
        ),
        {"id": member_id, "email": member_email},
    )
    await db.commit()
    resp = await client.post(
        f"/workspaces/{workspace_id}/members/invite",
        headers=owner_headers,
        json={"email": member_email, "role": "editor"},
    )
    assert resp.status_code == 201, resp.text
    # Insert session for this member
    token = f"test_sess_{uuid.uuid4().hex}"
    from datetime import datetime, timedelta, timezone
    expires_at = datetime.now(timezone.utc) + timedelta(days=1)
    await db.execute(
        sa_text(
            'INSERT INTO session (id, "userId", "expiresAt", token) VALUES (:id, :uid, :exp, :tok)'
        ),
        {"id": str(uuid.uuid4()), "uid": member_id, "exp": expires_at, "tok": token},
    )
    await db.commit()
    return member_id, token


async def _add_personal_collaborator(
    db: AsyncSession,
    resume_id: str,
    owner_headers: dict,
    collaborator_headers: dict,
    role: str,
) -> None:
    async def user_id(headers: dict) -> str:
        token = headers["Authorization"].removeprefix("Bearer ")
        result = await db.execute(
            sa_text('SELECT "userId" FROM session WHERE token = :token'),
            {"token": token},
        )
        return result.scalar_one()

    await db.execute(
        sa_text(
            "INSERT INTO resume_collaborators "
            "(resume_id, user_id, role, invited_by) "
            "VALUES (:resume_id, :user_id, :role, :invited_by)"
        ),
        {
            "resume_id": resume_id,
            "user_id": await user_id(collaborator_headers),
            "role": role,
            "invited_by": await user_id(owner_headers),
        },
    )
    await db.commit()


# ── Add comment ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestAddComment:
    async def test_owner_can_add_personal_comment(self, client: AsyncClient, team_auth_headers: dict):
        resume = await _create_resume(client, team_auth_headers)
        resp = await client.post(
            f"/resumes/{resume['id']}/comments",
            headers=team_auth_headers,
            json={"content": "Nice work here"},
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["content"] == "Nice work here"
        assert data["workspace_id"] is None
        assert data["resolved"] is False

    async def test_comment_with_line_number(self, client: AsyncClient, team_auth_headers: dict):
        resume = await _create_resume(client, team_auth_headers)
        comment = await _add_comment(client, team_auth_headers, resume["id"], line_number=42)
        assert comment["line_number"] == 42

    async def test_workspace_member_can_add_comment(
        self, client: AsyncClient, team_auth_headers: dict, db_session: AsyncSession
    ):
        ws = await _create_workspace(client, team_auth_headers)
        resume = await _create_resume(client, team_auth_headers)
        await _share_resume(client, team_auth_headers, ws["id"], resume["id"])

        _, token = await _create_member(db_session, client, team_auth_headers, ws["id"])
        member_headers = {"Authorization": f"Bearer {token}"}

        resp = await client.post(
            f"/resumes/{resume['id']}/comments",
            headers=member_headers,
            json={"content": "Workspace comment", "workspace_id": ws["id"]},
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["workspace_id"] == ws["id"]

    async def test_non_owner_cannot_add_personal_comment(
        self, client: AsyncClient, team_auth_headers: dict, team_auth_headers2: dict
    ):
        """User2 cannot comment on user1's resume without workspace context."""
        resume = await _create_resume(client, team_auth_headers)
        resp = await client.post(
            f"/resumes/{resume['id']}/comments",
            headers=team_auth_headers2,
            json={"content": "Unauthorized"},
        )
        # No collaborator relationship: indistinguishable from a missing resume.
        assert resp.status_code == 404

    @pytest.mark.parametrize("role", ["editor", "commenter"])
    async def test_writable_personal_collaborator_can_add_comment(
        self,
        role: str,
        client: AsyncClient,
        team_auth_headers: dict,
        team_auth_headers2: dict,
        db_session: AsyncSession,
    ):
        resume = await _create_resume(client, team_auth_headers)
        await _add_personal_collaborator(
            db_session, resume["id"], team_auth_headers, team_auth_headers2, role
        )

        response = await client.post(
            f"/resumes/{resume['id']}/comments",
            headers=team_auth_headers2,
            json={"content": "Personal collaborator comment"},
        )

        assert response.status_code == 201, response.text

    async def test_viewer_can_list_but_cannot_add_personal_comment(
        self,
        client: AsyncClient,
        team_auth_headers: dict,
        team_auth_headers2: dict,
        db_session: AsyncSession,
    ):
        resume = await _create_resume(client, team_auth_headers)
        await _add_comment(client, team_auth_headers, resume["id"])
        await _add_personal_collaborator(
            db_session, resume["id"], team_auth_headers, team_auth_headers2, "viewer"
        )

        listed = await client.get(
            f"/resumes/{resume['id']}/comments", headers=team_auth_headers2
        )
        denied = await client.post(
            f"/resumes/{resume['id']}/comments",
            headers=team_auth_headers2,
            json={"content": "Viewer write"},
        )

        assert listed.status_code == 200, listed.text
        assert len(listed.json()) == 1
        assert denied.status_code == 403

    async def test_workspace_viewer_cannot_add_comment(
        self, client: AsyncClient, team_auth_headers: dict, db_session: AsyncSession
    ):
        ws = await _create_workspace(client, team_auth_headers)
        resume = await _create_resume(client, team_auth_headers)
        await _share_resume(client, team_auth_headers, ws["id"], resume["id"])
        member_id, token = await _create_member(db_session, client, team_auth_headers, ws["id"])
        await db_session.execute(
            sa_text("UPDATE workspace_members SET role = 'viewer' WHERE workspace_id = :ws AND user_id = :uid"),
            {"ws": ws["id"], "uid": member_id},
        )
        await db_session.commit()
        response = await client.post(
            f"/resumes/{resume['id']}/comments",
            headers={"Authorization": f"Bearer {token}"},
            json={"workspace_id": ws["id"], "content": "viewer cannot write"},
        )
        assert response.status_code == 403

    async def test_workspace_viewer_cannot_enumerate_mention_participants(
        self, client: AsyncClient, team_auth_headers: dict, db_session: AsyncSession
    ):
        ws = await _create_workspace(client, team_auth_headers)
        resume = await _create_resume(client, team_auth_headers)
        await _share_resume(client, team_auth_headers, ws["id"], resume["id"])
        member_id, token = await _create_member(db_session, client, team_auth_headers, ws["id"])
        await db_session.execute(
            sa_text("UPDATE workspace_members SET role = 'viewer' WHERE workspace_id = :ws AND user_id = :uid"),
            {"ws": ws["id"], "uid": member_id},
        )
        await db_session.commit()

        response = await client.get(
            f"/resumes/{resume['id']}/comments/participants?workspace_id={ws['id']}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 403

    async def test_mentions_are_deduplicated_and_self_is_not_persisted(
        self,
        client: AsyncClient,
        team_auth_headers: dict,
        db_session: AsyncSession,
    ):
        resume = await _create_resume(client, team_auth_headers)
        collaborator_id, _ = await _create_member(
            db_session, client, team_auth_headers, (await _create_workspace(client, team_auth_headers))["id"]
        )
        owner_id = (
            await db_session.execute(
                sa_text('SELECT "userId" FROM session WHERE token = :token'),
                {"token": team_auth_headers["Authorization"].removeprefix("Bearer ")},
            )
        ).scalar_one()
        await db_session.execute(
            sa_text("INSERT INTO resume_collaborators (resume_id, user_id, role, invited_by) VALUES (:rid, :uid, 'commenter', :inviter)"),
            {"rid": resume["id"], "uid": collaborator_id, "inviter": owner_id},
        )
        await db_session.commit()
        with patch("app.workers.email_worker.submit_comment_mention_email") as enqueue:
            response = await client.post(
                f"/resumes/{resume['id']}/comments",
                headers=team_auth_headers,
                json={
                    "content": "Hi @Member",
                    "mentioned_user_ids": [collaborator_id, collaborator_id, owner_id],
                },
            )
        assert response.status_code == 201, response.text
        assert [m["user_id"] for m in response.json()["mentions"]] == [collaborator_id]
        assert "email" not in response.json()["mentions"][0]
        enqueue.assert_called_once()

    async def test_workspace_picker_excludes_personal_collaborator_from_other_scope(
        self, client: AsyncClient, team_auth_headers: dict, db_session: AsyncSession
    ):
        workspace = await _create_workspace(client, team_auth_headers, "Shared scope")
        other_workspace = await _create_workspace(client, team_auth_headers, "Other scope")
        resume = await _create_resume(client, team_auth_headers)
        await _share_resume(client, team_auth_headers, workspace["id"], resume["id"])
        unrelated_id, _ = await _create_member(db_session, client, team_auth_headers, other_workspace["id"])
        owner_id = (
            await db_session.execute(
                sa_text('SELECT "userId" FROM session WHERE token = :token'),
                {"token": team_auth_headers["Authorization"].removeprefix("Bearer ")},
            )
        ).scalar_one()
        await db_session.execute(
            sa_text("INSERT INTO resume_collaborators (resume_id, user_id, role, invited_by) VALUES (:rid, :uid, 'commenter', :inviter)"),
            {"rid": resume["id"], "uid": unrelated_id, "inviter": owner_id},
        )
        await db_session.commit()

        response = await client.get(
            f"/resumes/{resume['id']}/comments/participants?workspace_id={workspace['id']}",
            headers=team_auth_headers,
        )
        assert response.status_code == 200, response.text
        assert unrelated_id not in {item["user_id"] for item in response.json()}

    async def test_removed_personal_collaborator_cannot_mutate_old_comment(
        self,
        client: AsyncClient,
        team_auth_headers: dict,
        team_auth_headers2: dict,
        db_session: AsyncSession,
    ):
        resume = await _create_resume(client, team_auth_headers)
        await _add_personal_collaborator(
            db_session, resume["id"], team_auth_headers, team_auth_headers2, "commenter"
        )
        comment = await _add_comment(client, team_auth_headers2, resume["id"])
        collaborator_id = (
            await db_session.execute(
                sa_text(
                    'SELECT "userId" FROM session WHERE token = :token'
                ),
                {
                    "token": team_auth_headers2["Authorization"].removeprefix("Bearer ")
                },
            )
        ).scalar_one()
        await db_session.execute(
            sa_text(
                "DELETE FROM resume_collaborators "
                "WHERE resume_id = :resume_id AND user_id = :user_id"
            ),
            {"resume_id": resume["id"], "user_id": collaborator_id},
        )
        await db_session.commit()

        response = await client.patch(
            f"/resumes/{resume['id']}/comments/{comment['id']}",
            headers=team_auth_headers2,
            json={"content": "No longer authorized"},
        )

        # Removed collaborator has no relationship: uniform not-found.
        assert response.status_code == 404

    async def test_non_member_cannot_add_workspace_comment(
        self, client: AsyncClient, team_auth_headers: dict, team_auth_headers2: dict
    ):
        ws = await _create_workspace(client, team_auth_headers)
        resume = await _create_resume(client, team_auth_headers)
        await _share_resume(client, team_auth_headers, ws["id"], resume["id"])

        resp = await client.post(
            f"/resumes/{resume['id']}/comments",
            headers=team_auth_headers2,
            json={"content": "Should fail", "workspace_id": ws["id"]},
        )
        assert resp.status_code == 403

    async def test_member_cannot_comment_on_unshared_resume(
        self, client: AsyncClient, team_auth_headers: dict, db_session: AsyncSession
    ):
        """IDOR guard: a workspace member cannot attach a comment to a resume that
        was never shared into that workspace (even though they belong to it)."""
        ws = await _create_workspace(client, team_auth_headers)
        # Resume is NOT shared into the workspace.
        resume = await _create_resume(client, team_auth_headers)

        _, token = await _create_member(db_session, client, team_auth_headers, ws["id"])
        member_headers = {"Authorization": f"Bearer {token}"}

        resp = await client.post(
            f"/resumes/{resume['id']}/comments",
            headers=member_headers,
            json={"content": "Hidden comment", "workspace_id": ws["id"]},
        )
        assert resp.status_code == 404

    async def test_member_cannot_list_comments_on_unshared_resume(
        self, client: AsyncClient, team_auth_headers: dict, db_session: AsyncSession
    ):
        """IDOR guard: workspace-scoped comment listing is blocked for resumes
        not shared into that workspace."""
        ws = await _create_workspace(client, team_auth_headers)
        resume = await _create_resume(client, team_auth_headers)  # not shared

        _, token = await _create_member(db_session, client, team_auth_headers, ws["id"])
        member_headers = {"Authorization": f"Bearer {token}"}

        resp = await client.get(
            f"/resumes/{resume['id']}/comments?workspace_id={ws['id']}",
            headers=member_headers,
        )
        assert resp.status_code == 404


# ── Current workspace access on mutations ────────────────────────────────────


@pytest.mark.asyncio
class TestWorkspaceMutationAccess:
    @pytest.mark.parametrize("mutation", ["edit", "delete", "resolve"])
    async def test_removed_member_cannot_mutate_old_workspace_comment(
        self,
        mutation: str,
        client: AsyncClient,
        team_auth_headers: dict,
        db_session: AsyncSession,
    ):
        ws = await _create_workspace(client, team_auth_headers)
        resume = await _create_resume(client, team_auth_headers)
        await _share_resume(client, team_auth_headers, ws["id"], resume["id"])

        member_id, token = await _create_member(db_session, client, team_auth_headers, ws["id"])
        member_headers = {"Authorization": f"Bearer {token}"}
        comment = await _add_comment(
            client,
            member_headers,
            resume["id"],
            content="Original workspace comment",
            workspace_id=ws["id"],
        )

        removed = await client.delete(
            f"/workspaces/{ws['id']}/members/{member_id}",
            headers=team_auth_headers,
        )
        assert removed.status_code == 204, removed.text

        comment_url = f"/resumes/{resume['id']}/comments/{comment['id']}"
        if mutation == "edit":
            response = await client.patch(
                comment_url,
                headers=member_headers,
                json={"content": "Changed after removal"},
            )
        elif mutation == "delete":
            response = await client.delete(comment_url, headers=member_headers)
        else:
            response = await client.patch(f"{comment_url}/resolve", headers=member_headers)

        assert response.status_code == 403, response.text

        listed = await client.get(
            f"/resumes/{resume['id']}/comments?workspace_id={ws['id']}",
            headers=team_auth_headers,
        )
        assert listed.status_code == 200, listed.text
        stored = next(item for item in listed.json() if item["id"] == comment["id"])
        assert stored["content"] == "Original workspace comment"
        assert stored["resolved"] is False


# ── Edit comment ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestEditComment:
    async def test_author_can_edit_own_comment(self, client: AsyncClient, team_auth_headers: dict):
        resume = await _create_resume(client, team_auth_headers)
        comment = await _add_comment(client, team_auth_headers, resume["id"])

        resp = await client.patch(
            f"/resumes/{resume['id']}/comments/{comment['id']}",
            headers=team_auth_headers,
            json={"content": "Updated content"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["content"] == "Updated content"

    async def test_non_author_cannot_edit(
        self, client: AsyncClient, team_auth_headers: dict, team_auth_headers2: dict, db_session: AsyncSession
    ):
        ws = await _create_workspace(client, team_auth_headers)
        resume = await _create_resume(client, team_auth_headers)
        await _share_resume(client, team_auth_headers, ws["id"], resume["id"])

        # Owner adds a comment
        comment = await _add_comment(
            client, team_auth_headers, resume["id"], workspace_id=ws["id"]
        )

        # Another non-member tries to edit → 403
        resp = await client.patch(
            f"/resumes/{resume['id']}/comments/{comment['id']}",
            headers=team_auth_headers2,
            json={"content": "Hijacked"},
        )
        assert resp.status_code == 403


# ── Delete comment ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestDeleteComment:
    async def test_author_can_delete_own_comment(self, client: AsyncClient, team_auth_headers: dict):
        resume = await _create_resume(client, team_auth_headers)
        comment = await _add_comment(client, team_auth_headers, resume["id"])

        del_resp = await client.delete(
            f"/resumes/{resume['id']}/comments/{comment['id']}",
            headers=team_auth_headers,
        )
        assert del_resp.status_code == 204

    async def test_non_author_cannot_delete(
        self, client: AsyncClient, team_auth_headers: dict, team_auth_headers2: dict
    ):
        resume = await _create_resume(client, team_auth_headers)
        comment = await _add_comment(client, team_auth_headers, resume["id"])

        resp = await client.delete(
            f"/resumes/{resume['id']}/comments/{comment['id']}",
            headers=team_auth_headers2,
        )
        # No collaborator relationship: indistinguishable from a missing resume.
        assert resp.status_code == 404


# ── Resolve comment ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestResolveComment:
    async def test_resume_owner_can_resolve_any_comment(
        self, client: AsyncClient, team_auth_headers: dict, db_session: AsyncSession
    ):
        ws = await _create_workspace(client, team_auth_headers)
        resume = await _create_resume(client, team_auth_headers)
        await _share_resume(client, team_auth_headers, ws["id"], resume["id"])

        # Member leaves a comment
        _, token = await _create_member(db_session, client, team_auth_headers, ws["id"])
        member_headers = {"Authorization": f"Bearer {token}"}
        comment = await _add_comment(
            client, member_headers, resume["id"], workspace_id=ws["id"]
        )

        # Resume owner resolves it
        resp = await client.patch(
            f"/resumes/{resume['id']}/comments/{comment['id']}/resolve",
            headers=team_auth_headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["resolved"] is True

    async def test_resolve_toggles_back_to_unresolved(self, client: AsyncClient, team_auth_headers: dict):
        resume = await _create_resume(client, team_auth_headers)
        comment = await _add_comment(client, team_auth_headers, resume["id"])

        # Resolve
        await client.patch(
            f"/resumes/{resume['id']}/comments/{comment['id']}/resolve",
            headers=team_auth_headers,
        )
        # Resolve again → unresolve
        resp = await client.patch(
            f"/resumes/{resume['id']}/comments/{comment['id']}/resolve",
            headers=team_auth_headers,
        )
        assert resp.json()["resolved"] is False


# ── List + filter ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestListComments:
    async def test_list_personal_comments(self, client: AsyncClient, team_auth_headers: dict):
        resume = await _create_resume(client, team_auth_headers)
        await _add_comment(client, team_auth_headers, resume["id"], content="Personal comment")

        resp = await client.get(f"/resumes/{resume['id']}/comments", headers=team_auth_headers)
        assert resp.status_code == 200
        assert any(c["content"] == "Personal comment" for c in resp.json())

    async def test_list_filters_by_workspace(
        self, client: AsyncClient, team_auth_headers: dict, db_session: AsyncSession
    ):
        ws = await _create_workspace(client, team_auth_headers)
        resume = await _create_resume(client, team_auth_headers)
        await _share_resume(client, team_auth_headers, ws["id"], resume["id"])

        # Add one personal and one workspace comment
        await _add_comment(client, team_auth_headers, resume["id"], content="Personal")
        await _add_comment(
            client, team_auth_headers, resume["id"], content="Workspace", workspace_id=ws["id"]
        )

        # Workspace-filtered list should only return workspace comment
        resp = await client.get(
            f"/resumes/{resume['id']}/comments?workspace_id={ws['id']}",
            headers=team_auth_headers,
        )
        assert resp.status_code == 200
        contents = [c["content"] for c in resp.json()]
        assert "Workspace" in contents
        assert "Personal" not in contents

    async def test_non_member_gets_403_on_workspace_list(
        self, client: AsyncClient, team_auth_headers: dict, team_auth_headers2: dict
    ):
        ws = await _create_workspace(client, team_auth_headers)
        resume = await _create_resume(client, team_auth_headers)
        await _share_resume(client, team_auth_headers, ws["id"], resume["id"])

        resp = await client.get(
            f"/resumes/{resume['id']}/comments?workspace_id={ws['id']}",
            headers=team_auth_headers2,
        )
        assert resp.status_code == 403
