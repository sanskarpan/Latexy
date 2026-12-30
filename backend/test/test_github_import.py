"""Tests for GitHub project import (Feature 1 — external sources to resume)."""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import JobFinalization
from app.services import github_projects_service as gh
from app.services.api_key_service import api_key_service
from app.services.encryption_service import encryption_service
from app.workers.github_import_worker import (
    _resolve_import_credentials,
    _store_result,
    submit_github_import,
)

# ── rank_repos (pure, no network) ────────────────────────────────────────────


def _repo(
    name,
    *,
    stars=0,
    forks=0,
    pinned=False,
    archived=False,
    readme_bytes=500,
    topics=None,
    description="A project",
    pushed_at="2026-07-01T00:00:00Z",
):
    return {
        "name": name,
        "owner": "octocat",
        "description": description,
        "url": f"https://github.com/octocat/{name}",
        "stars": stars,
        "forks": forks,
        "primary_language": "Python",
        "topics": topics or [],
        "pushed_at": pushed_at,
        "is_archived": archived,
        "readme_bytes": readme_bytes,
        "pinned": pinned,
    }


class TestPublicOnlyRepositoryDiscovery:
    def test_graphql_connection_filters_public_visibility(self):
        assert "privacy: PUBLIC" in gh._CANDIDATES_QUERY
        assert "isPrivate" in gh._REPO_FIELDS

    def test_private_pinned_repository_is_rejected_defensively(self):
        private_node = {
            "name": "confidential-product",
            "isPrivate": True,
            "owner": {"login": "octocat"},
            "readmeMd": {"byteSize": 4000},
        }

        assert gh._parse_repo_node(private_node, pinned=True) is None

    def test_missing_visibility_is_rejected_fail_closed(self):
        malformed_node = {
            "name": "unknown-visibility",
            "owner": {"login": "octocat"},
            "readmeMd": {"byteSize": 4000},
        }

        assert gh._parse_repo_node(malformed_node, pinned=True) is None

    def test_public_pinned_repository_remains_importable(self):
        public_node = {
            "name": "public-project",
            "isPrivate": False,
            "owner": {"login": "octocat"},
            "readmeMd": {"byteSize": 4000},
        }

        parsed = gh._parse_repo_node(public_node, pinned=True)

        assert parsed is not None
        assert parsed["name"] == "public-project"
        assert parsed["pinned"] is True


class TestRankRepos:
    def test_orders_by_score_stars_dominate(self):
        repos = [
            _repo("low", stars=1, forks=0),
            _repo("high", stars=5000, forks=800),
            _repo("mid", stars=100, forks=20),
        ]
        ranked = gh.rank_repos(repos)
        assert [r["name"] for r in ranked] == ["high", "mid", "low"]
        # scores are attached and monotonically non-increasing
        scores = [r["score"] for r in ranked]
        assert scores == sorted(scores, reverse=True)

    def test_pinned_boost_beats_a_more_popular_organic_repo(self):
        repos = [
            _repo("popular", stars=100000, forks=50000, pinned=False),
            _repo("pinned", stars=3, forks=1, pinned=True),
        ]
        ranked = gh.rank_repos(repos)
        assert ranked[0]["name"] == "pinned"

    def test_excludes_archived_and_short_readme(self):
        repos = [
            _repo("good", stars=10),
            _repo("archived", stars=999, archived=True),
            _repo("stub", stars=999, readme_bytes=40),  # README < 100 chars
        ]
        ranked = gh.rank_repos(repos)
        names = {r["name"] for r in ranked}
        assert names == {"good"}

    def test_returns_at_most_six(self):
        repos = [_repo(f"r{i}", stars=i) for i in range(20)]
        ranked = gh.rank_repos(repos)
        assert len(ranked) == 6


# ── summarize_project (BYOK → platform → metadata fallback) ─────────────────


def _summary_client():
    client = MagicMock()
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = (
        '{"summary":"Platform summary","suggested_bullets":["Built a service"],'
        '"tech":["Python"]}'
    )
    client.chat.completions.create.return_value = response
    return client


class TestSummarizeProject:
    def test_platform_key_used_when_byok_missing(self, monkeypatch):
        monkeypatch.setattr(gh.settings, "OPENAI_API_KEY", "sk-platform")
        client = _summary_client()
        with patch("openai.OpenAI", return_value=client) as openai_client:
            summary = gh.summarize_project(
                _repo("acme"), "# Acme\nA useful project", {"Python": 100}, None
            )

        openai_client.assert_called_once_with(
            api_key="sk-platform", base_url="https://api.openai.com/v1"
        )
        assert summary["summary"] == "Platform summary"
        assert summary["suggested_bullets"] == ["Built a service"]

    def test_byok_key_takes_precedence_over_platform_key(self, monkeypatch):
        monkeypatch.setattr(gh.settings, "OPENAI_API_KEY", "sk-platform")
        client = _summary_client()
        with patch("openai.OpenAI", return_value=client) as openai_client:
            gh.summarize_project(
                _repo("acme"),
                "# Acme\nA useful project",
                {"Python": 100},
                "sk-user",
            )

        openai_client.assert_called_once_with(
            api_key="sk-user", base_url="https://api.openai.com/v1"
        )

    def test_no_available_key_degrades_to_metadata(self, monkeypatch):
        monkeypatch.setattr(gh.settings, "OPENAI_API_KEY", "")
        with patch("openai.OpenAI") as openai_client:
            summary = gh.summarize_project(
                _repo("acme", description="Metadata description"),
                "# Acme\nA useful project",
                {"Python": 100},
                None,
            )

        openai_client.assert_not_called()
        assert summary == {
            "summary": "Metadata description",
            "suggested_bullets": [],
            "tech": ["Python"],
        }

    def test_gpt6_uses_max_completion_tokens_without_temperature(self, monkeypatch):
        monkeypatch.setattr(gh.settings, "OPENAI_API_KEY", "sk-platform")
        monkeypatch.setattr(gh.settings, "OPENAI_MODEL", "gpt-6-luna")
        client = _summary_client()
        with patch("openai.OpenAI", return_value=client):
            gh.summarize_project(
                _repo("acme"), "# Acme\nA useful project", {"Python": 100}, None
            )

        kwargs = client.chat.completions.create.call_args.kwargs
        assert kwargs["max_completion_tokens"] == 600
        assert "max_tokens" not in kwargs
        assert "temperature" not in kwargs


# ── build_project_evidence (pure) ────────────────────────────────────────────


class TestBuildProjectEvidence:
    def test_shape(self):
        repo = _repo("acme", stars=42, forks=7, pushed_at="2026-06-15T00:00:00Z")
        repo["raw_excerpt"] = "# Acme\nDoes things." * 5
        summary = {
            "summary": "Acme does things well.",
            "suggested_bullets": ["Built X", "Shipped Y"],
            "tech": ["Python", "Redis"],
        }
        ev = gh.build_project_evidence(repo, summary)

        assert ev["source"] == "github"
        assert ev["title"] == "acme"
        assert ev["description"] == "Acme does things well."
        assert ev["tech"] == ["Python", "Redis"]
        assert ev["metrics"] == {"stars": 42, "forks": 7}
        assert ev["dates"] == {"last_active": "2026-06-15T00:00:00Z"}
        assert ev["url"] == "https://github.com/octocat/acme"
        assert ev["suggested_bullets"] == ["Built X", "Shipped Y"]
        assert "raw_excerpt" in ev
        # required keys, exactly
        assert set(ev.keys()) == {
            "source",
            "title",
            "description",
            "tech",
            "metrics",
            "dates",
            "url",
            "suggested_bullets",
            "raw_excerpt",
        }

    def test_falls_back_to_repo_description_when_summary_blank(self):
        repo = _repo("acme", description="Fallback desc")
        ev = gh.build_project_evidence(repo, {"summary": "", "tech": [], "suggested_bullets": []})
        assert ev["description"] == "Fallback desc"


# ── result envelope round-trip ───────────────────────────────────────────────


def test_result_envelope_round_trip():
    payload = {"status": "completed", "projects": [{"title": "x"}]}
    encoded = gh.encode_result(payload)
    assert gh.decode_result(encoded) == payload
    assert gh.decode_result(None) is None
    assert gh.decode_result("!!not-base64!!") is None


def test_worker_result_envelope_is_owner_bound():
    redis = MagicMock()
    redis.exists.return_value = 0
    with patch(
        "app.workers.github_import_worker.get_worker_redis",
        return_value=redis,
    ), patch(
        "app.workers.event_publisher.get_worker_redis",
        return_value=redis,
    ):
        _store_result(
            "job-1",
            "user-1",
            {"status": "completed", "projects": [{"title": "safe"}]},
        )

    # Legacy imports without a lifecycle still use the atomic first-writer
    # Lua path; a plain ``SET`` would allow a late failure to overwrite the
    # completed envelope.  The canonical success flag is required by the
    # shared finalization arbiter.
    script, _numkeys, key, raw, _ttl = redis.eval.call_args.args
    assert key == gh.import_result_key("job-1")
    assert "EXISTS" in script and "SET" in script
    assert gh.decode_result(raw) == {
        "user_id": "user-1",
        "status": "completed",
        "projects": [{"title": "safe"}],
        "success": True,
    }


def test_submission_payload_contains_identifiers_not_credentials(monkeypatch):
    monkeypatch.setenv("DEPLOY_TARGET", "modal")
    with patch("app.core.modal_dispatch.spawn") as spawn:
        submit_github_import("job-1", "user-1", user_plan="pro")

    function_name, payload = spawn.call_args.args
    assert function_name == "run_github_import_task"
    assert payload == {"job_id": "job-1", "user_id": "user-1", "allow_byok": True}
    assert "github_token" not in payload
    assert "api_key" not in payload


def test_celery_submission_payload_contains_no_credentials(monkeypatch):
    monkeypatch.delenv("DEPLOY_TARGET", raising=False)
    with patch(
        "app.workers.github_import_worker.import_github_projects_task.apply_async"
    ) as apply_async:
        submit_github_import("job-2", "user-2", user_plan="free")

    payload = apply_async.call_args.kwargs["kwargs"]
    assert payload == {"job_id": "job-2", "user_id": "user-2", "allow_byok": True}
    assert "github_token" not in payload
    assert "api_key" not in payload


async def test_worker_resolves_current_credentials(db_session, auth_headers):
    user_id = await _connect_github(db_session, auth_headers)
    encrypted_api_key = api_key_service.encryption.encrypt("sk-worker-only")
    await db_session.execute(
        text(
            "INSERT INTO user_api_keys "
            "(id, user_id, provider, encrypted_key, key_name, is_active) "
            "VALUES (:id, :user_id, 'openai', :encrypted_key, 'Worker test', true)"
        ),
        {
            "id": str(uuid.uuid4()),
            "user_id": user_id,
            "encrypted_key": encrypted_api_key,
        },
    )
    await db_session.commit()

    github_token, api_key = await _resolve_import_credentials(
        user_id,
        async_sessionmaker(db_session.bind, expire_on_commit=False),
    )

    assert github_token == "gho_testtoken"
    assert api_key == "sk-worker-only"


async def test_worker_reads_revoked_github_state_at_execution(db_session, auth_headers):
    user_id = await _user_id_for_headers(db_session, auth_headers)

    github_token, api_key = await _resolve_import_credentials(
        user_id,
        async_sessionmaker(db_session.bind, expire_on_commit=False),
    )

    assert github_token is None
    assert api_key is None


async def test_worker_uses_platform_fallback_for_undecryptable_byok(db_session, auth_headers):
    user_id = await _connect_github(db_session, auth_headers)
    await db_session.execute(
        text(
            "INSERT INTO user_api_keys "
            "(id, user_id, provider, encrypted_key, key_name, is_active) "
            "VALUES (:id, :user_id, 'openai', 'not-encrypted', 'Broken key', true)"
        ),
        {"id": str(uuid.uuid4()), "user_id": user_id},
    )
    await db_session.commit()

    github_token, api_key = await _resolve_import_credentials(
        user_id,
        async_sessionmaker(db_session.bind, expire_on_commit=False),
    )

    assert github_token == "gho_testtoken"
    assert api_key is None


async def test_worker_fails_closed_for_undecryptable_github_token(db_session, auth_headers):
    user_id = await _user_id_for_headers(db_session, auth_headers)
    await db_session.execute(
        text("UPDATE users SET github_access_token = 'not-encrypted' WHERE id = :id"),
        {"id": user_id},
    )
    await db_session.commit()

    with pytest.raises(Exception):
        await _resolve_import_credentials(
            user_id,
            async_sessionmaker(db_session.bind, expire_on_commit=False),
        )


# ── Endpoint tests ───────────────────────────────────────────────────────────


async def _user_id_for_headers(db_session, headers) -> str:
    row = await db_session.execute(
        text('SELECT "userId" FROM session WHERE token = :t'),
        {"t": headers["Authorization"].replace("Bearer ", "")},
    )
    return row.scalar_one()


async def _connect_github(db_session, headers) -> str:
    """Set an encrypted GitHub token on the auth_headers user; return user_id."""
    user_id = await _user_id_for_headers(db_session, headers)
    await db_session.execute(
        text("UPDATE users SET github_access_token = :tok, github_username = 'octocat' WHERE id = :id"),
        {"tok": encryption_service.encrypt("gho_testtoken"), "id": user_id},
    )
    await db_session.commit()
    return user_id


class TestImportEndpoints:
    async def test_post_requires_connected_github(self, client, auth_headers):
        """Without a connected GitHub account the POST returns 400."""
        resp = await client.post("/github/import-projects", headers=auth_headers)
        assert resp.status_code == 400
        assert "not connected" in resp.json()["detail"].lower()

    async def test_post_returns_job_id(self, client, auth_headers, db_session, monkeypatch):
        user_id = await _connect_github(db_session, auth_headers)
        await db_session.execute(
            text("UPDATE users SET subscription_plan='byok', subscription_status='active' WHERE id=:id"),
            {"id": user_id},
        )
        await db_session.commit()
        budget = AsyncMock()
        monkeypatch.setattr(
            "app.api.github_routes.enforce_external_budget", budget
        )

        captured = {}

        def _fake_submit(*, job_id, user_id, user_plan="free", quota_refund=None, allow_byok=True):
            captured.update(
                job_id=job_id,
                user_id=user_id,
                user_plan=user_plan,
                quota_refund=quota_refund,
                allow_byok=allow_byok,
            )
            return job_id

        monkeypatch.setattr("app.api.github_routes.submit_github_import", _fake_submit)

        resp = await client.post("/github/import-projects", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert "job_id" in body and body["job_id"]
        assert set(captured) == {"job_id", "user_id", "user_plan", "quota_refund", "allow_byok"}
        assert captured["allow_byok"] is True
        assert captured["job_id"] == body["job_id"]
        assert captured["quota_refund"]["dimension"] == "ai_assists"
        assert captured["quota_refund"]["user_id"] == user_id
        assert budget.await_args.kwargs["client_id"] == f"user:{user_id}"

        from app.core.redis import get_redis_client

        redis = await get_redis_client()
        marker = gh.decode_result(await redis.get(gh.import_result_key(body["job_id"])))
        assert marker == {
            "user_id": user_id,
            "status": "pending",
            "projects": [],
        }
        assert await redis.hget(
            f"latexy:job:{body['job_id']}:lifecycle", "status"
        ) == "queued"
        assert await redis.exists(f"latexy:job:{body['job_id']}:dispatch-started")

    async def test_budget_rejection_refunds_reserved_quota(
        self, client, auth_headers, db_session
    ):
        await _connect_github(db_session, auth_headers)
        with (
            patch(
                "app.api.github_routes.enforce_external_budget",
                AsyncMock(side_effect=HTTPException(status_code=429, detail="limited")),
            ),
            patch(
                "app.api.github_routes.entitlement_service.refund_quota",
                AsyncMock(),
            ) as refund,
        ):
            resp = await client.post("/github/import-projects", headers=auth_headers)

        assert resp.status_code == 429
        refund.assert_awaited_once()

    async def test_get_returns_404_when_absent(self, client, auth_headers):
        resp = await client.get(f"/github/import-projects/{uuid.uuid4()}", headers=auth_headers)
        assert resp.status_code == 404

    async def test_get_returns_pending_for_owned_marker(self, client, auth_headers, db_session):
        from app.core.redis import get_redis_client

        user_id = await _user_id_for_headers(db_session, auth_headers)
        job_id = str(uuid.uuid4())
        redis = await get_redis_client()
        await redis.set(
            gh.import_result_key(job_id),
            gh.encode_result(
                {
                    "user_id": user_id,
                    "status": "pending",
                    "projects": [],
                }
            ),
            ex=gh.IMPORT_RESULT_TTL,
        )

        resp = await client.get(f"/github/import-projects/{job_id}", headers=auth_headers)
        assert resp.status_code == 200
        assert resp.json() == {
            "status": "pending",
            "projects": [],
            "error": None,
        }

    async def test_get_returns_stored_evidence(self, client, auth_headers, db_session):
        from app.core.redis import get_redis_client

        user_id = await _user_id_for_headers(db_session, auth_headers)
        job_id = str(uuid.uuid4())
        projects = [
            {
                "source": "github",
                "title": "acme",
                "description": "does things",
                "tech": ["Python"],
                "metrics": {"stars": 9, "forks": 2},
                "dates": {"last_active": "2026-07-01T00:00:00Z"},
                "url": "https://github.com/octocat/acme",
                "suggested_bullets": ["Built acme"],
                "raw_excerpt": "# acme",
            }
        ]
        redis = await get_redis_client()
        await redis.set(
            gh.import_result_key(job_id),
            gh.encode_result(
                {
                    "user_id": user_id,
                    "status": "completed",
                    "projects": projects,
                }
            ),
            ex=gh.IMPORT_RESULT_TTL,
        )

        resp = await client.get(f"/github/import-projects/{job_id}", headers=auth_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "completed"
        assert body["projects"] == projects

    async def test_get_recovers_owned_terminal_evidence_after_redis_expiry(
        self, client, auth_headers, db_session
    ):
        user_id = await _user_id_for_headers(db_session, auth_headers)
        job_id = str(uuid.uuid4())
        projects = [{"source": "github", "title": "durable-project"}]
        db_session.add(
            JobFinalization(
                job_id=job_id,
                user_id=user_id,
                job_type="github_import",
                owner_token="github-import-task-recovery",
                owner_epoch=1,
                state="completed",
                terminal_result="completed",
                result_payload={"success": True, "projects": projects},
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        await db_session.commit()

        resp = await client.get(f"/github/import-projects/{job_id}", headers=auth_headers)
        assert resp.status_code == 200
        assert resp.json() == {
            "status": "completed",
            "projects": projects,
            "error": None,
        }

    async def test_get_reconciles_pending_marker_after_durable_commit(
        self, client, auth_headers, db_session
    ):
        from app.core.redis import get_redis_client

        user_id = await _user_id_for_headers(db_session, auth_headers)
        job_id = str(uuid.uuid4())
        projects = [{"source": "github", "title": "after-publication-crash"}]
        db_session.add(
            JobFinalization(
                job_id=job_id,
                user_id=user_id,
                job_type="github_import",
                owner_token="github-import-task-pending-marker",
                owner_epoch=1,
                state="completed",
                terminal_result="completed",
                result_payload={"success": True, "projects": projects},
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        await db_session.commit()
        redis = await get_redis_client()
        await redis.set(
            gh.import_result_key(job_id),
            gh.encode_result({"user_id": user_id, "status": "pending", "projects": []}),
            ex=gh.IMPORT_RESULT_TTL,
        )

        resp = await client.get(f"/github/import-projects/{job_id}", headers=auth_headers)
        assert resp.status_code == 200
        assert resp.json() == {
            "status": "completed",
            "projects": projects,
            "error": None,
        }

    async def test_get_recovery_requires_github_import_type_and_owner(
        self, client, auth_headers, auth_headers2, db_session
    ):
        owner_id = await _user_id_for_headers(db_session, auth_headers)
        job_id = str(uuid.uuid4())
        db_session.add(
            JobFinalization(
                job_id=job_id,
                user_id=owner_id,
                job_type="latex_compilation",
                owner_token="github-import-misclassified",
                owner_epoch=1,
                state="completed",
                terminal_result="completed",
                result_payload={"success": True, "projects": [{"title": "private"}]},
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        await db_session.commit()

        owner_resp = await client.get(f"/github/import-projects/{job_id}", headers=auth_headers)
        assert owner_resp.status_code == 404
        other_resp = await client.get(f"/github/import-projects/{job_id}", headers=auth_headers2)
        assert other_resp.status_code == 404

    async def test_get_recovery_hides_expired_and_failed_diagnostics(
        self, client, auth_headers, db_session
    ):
        user_id = await _user_id_for_headers(db_session, auth_headers)
        expired_id = str(uuid.uuid4())
        failed_id = str(uuid.uuid4())
        db_session.add_all(
            [
                JobFinalization(
                    job_id=expired_id,
                    user_id=user_id,
                    owner_token="github-import-expired",
                    owner_epoch=1,
                    state="completed",
                    terminal_result="completed",
                    result_payload={"success": True, "projects": [{"title": "expired"}]},
                    expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
                ),
                JobFinalization(
                    job_id=failed_id,
                    user_id=user_id,
                    job_type="github_import",
                    # Pre-dispatch failures have no admitted owner; the
                    # durable job type, not an owner-token guess, authorizes
                    # this read recovery.
                    owner_token=None,
                    owner_epoch=1,
                    state="failed",
                    terminal_result="failed",
                    failure_code="provider_failure",
                    result_payload={
                        "success": False,
                        "error": "secret provider diagnostics",
                    },
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
            ]
        )
        await db_session.commit()

        expired_resp = await client.get(f"/github/import-projects/{expired_id}", headers=auth_headers)
        assert expired_resp.status_code == 404
        failed_resp = await client.get(f"/github/import-projects/{failed_id}", headers=auth_headers)
        assert failed_resp.status_code == 200
        assert failed_resp.json() == {
            "status": "failed",
            "projects": [],
            "error": "Job failed",
        }
        assert "secret" not in failed_resp.text

    async def test_get_returns_owned_failure(self, client, auth_headers, db_session):
        from app.core.redis import get_redis_client

        user_id = await _user_id_for_headers(db_session, auth_headers)
        job_id = str(uuid.uuid4())
        redis = await get_redis_client()
        await redis.set(
            gh.import_result_key(job_id),
            gh.encode_result(
                {
                    "user_id": user_id,
                    "status": "failed",
                    "projects": [],
                    "error": "GitHub unavailable",
                }
            ),
            ex=gh.IMPORT_RESULT_TTL,
        )

        resp = await client.get(f"/github/import-projects/{job_id}", headers=auth_headers)
        assert resp.status_code == 200
        assert resp.json() == {
            "status": "failed",
            "projects": [],
            "error": "GitHub unavailable",
        }

    async def test_get_hides_another_users_job(self, client, auth_headers, auth_headers2, db_session):
        from app.core.redis import get_redis_client

        owner_id = await _user_id_for_headers(db_session, auth_headers)
        job_id = str(uuid.uuid4())
        redis = await get_redis_client()
        await redis.set(
            gh.import_result_key(job_id),
            gh.encode_result(
                {
                    "user_id": owner_id,
                    "status": "completed",
                    "projects": [{"title": "private-to-owner"}],
                }
            ),
            ex=gh.IMPORT_RESULT_TTL,
        )

        resp = await client.get(f"/github/import-projects/{job_id}", headers=auth_headers2)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Import job not found"

    async def test_get_hides_legacy_ownerless_result(self, client, auth_headers):
        from app.core.redis import get_redis_client

        job_id = str(uuid.uuid4())
        redis = await get_redis_client()
        await redis.set(
            gh.import_result_key(job_id),
            gh.encode_result(
                {
                    "status": "completed",
                    "projects": [{"title": "legacy"}],
                }
            ),
            ex=gh.IMPORT_RESULT_TTL,
        )

        resp = await client.get(f"/github/import-projects/{job_id}", headers=auth_headers)
        assert resp.status_code == 404

    async def test_get_surfaces_lifecycle_failure_for_stale_pending_marker(
        self, client, auth_headers, db_session
    ):
        from app.core.redis import get_redis_client

        user_id = await _user_id_for_headers(db_session, auth_headers)
        job_id = str(uuid.uuid4())
        redis = await get_redis_client()
        await redis.set(
            gh.import_result_key(job_id),
            gh.encode_result(
                {"user_id": user_id, "status": "pending", "projects": []}
            ),
            ex=gh.IMPORT_RESULT_TTL,
        )
        await redis.set(
            f"latexy:job:{job_id}:result",
            '{"success": false, "error": "Job timed out"}',
            ex=86400,
        )

        resp = await client.get(f"/github/import-projects/{job_id}", headers=auth_headers)

        assert resp.status_code == 200
        assert resp.json() == {
            "status": "failed",
            "projects": [],
            "error": "Job timed out",
        }

    async def test_broker_response_loss_preserves_pending_marker(
        self, client, auth_headers, db_session, monkeypatch
    ):
        from app.core.redis import get_redis_client

        await _connect_github(db_session, auth_headers)
        captured_job_id = None

        def _fail_submit(**kwargs):
            nonlocal captured_job_id
            captured_job_id = kwargs["job_id"]
            raise RuntimeError("queue unavailable")

        monkeypatch.setattr("app.api.github_routes.submit_github_import", _fail_submit)

        resp = await client.post("/github/import-projects", headers=auth_headers)
        assert resp.status_code == 200
        assert captured_job_id is not None
        redis = await get_redis_client()
        marker = gh.decode_result(await redis.get(gh.import_result_key(captured_job_id)))
        assert marker["status"] == "pending"
        assert await redis.hget(
            f"latexy:job:{captured_job_id}:lifecycle", "status"
        ) == "dispatching"

    async def test_endpoints_require_auth(self, client):
        assert (await client.post("/github/import-projects")).status_code in (401, 403)
        assert (await client.get(f"/github/import-projects/{uuid.uuid4()}")).status_code in (401, 403)
