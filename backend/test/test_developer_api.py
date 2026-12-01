from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_developer_api_daily_limit
from app.database.models import Compilation, DeveloperAPIKey, JobFinalization
from app.services.ats_scoring_service import ATSScoreResult


async def _ensure_developer_api_schema(db: AsyncSession) -> None:
    await db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS developer_api_keys (
              id UUID PRIMARY KEY,
              user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              key_hash TEXT NOT NULL UNIQUE,
              key_prefix VARCHAR(32) NOT NULL,
              name VARCHAR(100) NOT NULL,
              last_used_at TIMESTAMPTZ,
              request_count INTEGER NOT NULL DEFAULT 0,
              is_active BOOLEAN NOT NULL DEFAULT TRUE,
              scopes TEXT[] NOT NULL DEFAULT '{"compile","optimize","ats","export"}',
              created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    )
    await db.commit()


async def _create_user(db: AsyncSession, plan: str = "free") -> tuple[str, str]:
    user_id = str(uuid.uuid4())
    email = f"test_{user_id.replace('-', '')}@example.com"
    await db.execute(
        text(
            """
            INSERT INTO users (id, email, name, email_verified, subscription_plan, subscription_status, trial_used)
            VALUES (:id, :email, 'Developer API Test', true, :plan, 'active', false)
            """
        ),
        {"id": user_id, "email": email, "plan": plan},
    )
    await db.commit()
    return user_id, email


async def _create_session(db: AsyncSession, user_id: str) -> str:
    token = f"test_sess_{uuid.uuid4().hex}"
    expires_at = datetime.now(timezone.utc) + timedelta(days=1)
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) '
            "VALUES (:id, :uid, :exp, :tok)"
        ),
        {"id": str(uuid.uuid4()), "uid": user_id, "exp": expires_at, "tok": token},
    )
    await db.commit()
    return token


async def _create_key(client: AsyncClient, session_token: str, name: str = "My App") -> dict:
    response = await client.post(
        "/developer/keys",
        json={"name": name},
        headers={"Authorization": f"Bearer {session_token}"},
    )
    assert response.status_code == 201
    return response.json()


class TestRateLimitFailClosed:
    async def test_consume_rate_limit_fails_closed_on_redis_error(self):
        """When Redis is unavailable, the limiter denies (fails closed), not open."""
        from app.services.developer_key_service import developer_key_service

        with patch(
            "app.services.developer_key_service.get_redis_cache_client",
            new=AsyncMock(side_effect=RuntimeError("redis down")),
        ):
            result = await developer_key_service.consume_rate_limit("user-1", "free")

        assert result["allowed"] is False
        assert result.get("unavailable") is True

    async def test_daily_counter_retains_the_full_usage_history_window(self):
        """A 24h TTL expired yesterday's counter before the 7-day history read it."""
        from app.services import developer_key_service as service_module

        fake_redis = AsyncMock()
        fake_redis.eval = AsyncMock(return_value=3)

        with patch.object(
            service_module,
            "get_redis_cache_client",
            new=AsyncMock(return_value=fake_redis),
        ):
            result = await service_module.developer_key_service.consume_rate_limit(
                "user-1", "pro"
            )

        assert result == {
            "allowed": True,
            "count": 3,
            "limit": get_developer_api_daily_limit("pro"),
        }
        args = fake_redis.eval.await_args.args
        assert args[0] == service_module._CONSUME_DAILY_USAGE
        assert args[1] == 1
        assert args[2].startswith("developer_api:usage:user-1:")
        assert args[3] == service_module.USAGE_KEY_TTL_SECONDS
        # The history reads today plus the previous six days.
        assert service_module.USAGE_KEY_TTL_SECONDS >= 8 * 86400

    async def test_consume_rate_limit_fails_closed_when_script_fails(self):
        from app.services.developer_key_service import developer_key_service

        failing_redis = AsyncMock()
        failing_redis.eval = AsyncMock(side_effect=RuntimeError("script disabled"))

        with patch(
            "app.services.developer_key_service.get_redis_cache_client",
            new=AsyncMock(return_value=failing_redis),
        ):
            result = await developer_key_service.consume_rate_limit("user-1", "free")

        assert result["allowed"] is False
        assert result.get("unavailable") is True


class TestDeveloperAPI:
    @pytest.mark.parametrize("terminal_state", ["completed", "failed", "cancelled"])
    async def test_terminal_decision_overrides_existing_processing_cache(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        terminal_state: str,
    ):
        from app.core.redis import get_redis_client

        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Partial publication key")
        job_id = str(uuid.uuid4())
        db_session.add(
            JobFinalization(
                job_id=job_id,
                user_id=user_id,
                state=terminal_state,
                terminal_result=terminal_state,
                result_payload={"success": terminal_state == "completed", "optimized_latex": "canonical"},
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        await db_session.commit()
        redis = await get_redis_client()
        for suffix, value in {
            "meta": {"job_id": job_id, "user_id": user_id},
            "state": {"status": "processing", "percent": 90},
            "result": {"success": True, "optimized_latex": "stale"},
        }.items():
            await redis.set(f"latexy:job:{job_id}:{suffix}", json.dumps(value), ex=60)
        response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers={"Authorization": f"Bearer {created['full_key']}"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == terminal_state
        if terminal_state == "completed":
            assert body["result"]["optimized_latex"] == "canonical"
        else:
            assert body["result"] is None
            assert body["error"] == ("Job cancelled" if terminal_state == "cancelled" else "Job failed")

    async def test_terminal_result_recovers_after_redis_expiry_for_exact_owner(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Recovery key")
        job_id = str(uuid.uuid4())
        db_session.add(
            JobFinalization(
                job_id=job_id,
                user_id=user_id,
                owner_token="latex-worker-recovery",
                owner_epoch=1,
                state="completed",
                terminal_result="completed",
                result_payload={"success": True, "optimized_latex": "\\section{Recovered}"},
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        await db_session.commit()

        response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers={"Authorization": f"Bearer {created['full_key']}"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "completed"
        assert body["result"]["optimized_latex"] == "\\section{Recovered}"

    async def test_terminal_recovery_does_not_cross_users_or_expiry(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        owner_id, _ = await _create_user(db_session, plan="pro")
        owner_session = await _create_session(db_session, owner_id)
        owner_key = await _create_key(client, owner_session, name="Owner recovery key")
        other_id, _ = await _create_user(db_session, plan="pro")
        other_session = await _create_session(db_session, other_id)
        other_key = await _create_key(client, other_session, name="Other recovery key")

        live_job = str(uuid.uuid4())
        expired_job = str(uuid.uuid4())
        anonymous_job = str(uuid.uuid4())
        db_session.add_all(
            [
                JobFinalization(
                    job_id=live_job,
                    user_id=owner_id,
                    owner_token="latex-worker-live",
                    owner_epoch=1,
                    state="completed",
                    terminal_result="completed",
                    result_payload={"success": True, "optimized_latex": "owned"},
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
                JobFinalization(
                    job_id=expired_job,
                    user_id=owner_id,
                    owner_token="latex-worker-expired",
                    owner_epoch=1,
                    state="completed",
                    terminal_result="completed",
                    result_payload={"success": True, "optimized_latex": "expired"},
                    expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
                ),
                JobFinalization(
                    job_id=anonymous_job,
                    user_id=None,
                    owner_token="latex-worker-anonymous",
                    owner_epoch=1,
                    state="completed",
                    terminal_result="completed",
                    result_payload={"success": True, "optimized_latex": "anonymous"},
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
            ]
        )
        await db_session.commit()

        owner_response = await client.get(
            f"/api/v1/jobs/{live_job}",
            headers={"Authorization": f"Bearer {owner_key['full_key']}"},
        )
        assert owner_response.status_code == 200
        other_response = await client.get(
            f"/api/v1/jobs/{live_job}",
            headers={"Authorization": f"Bearer {other_key['full_key']}"},
        )
        assert other_response.status_code == 404
        expired_response = await client.get(
            f"/api/v1/jobs/{expired_job}",
            headers={"Authorization": f"Bearer {owner_key['full_key']}"},
        )
        assert expired_response.status_code == 404
        anonymous_response = await client.get(
            f"/api/v1/jobs/{anonymous_job}",
            headers={"Authorization": f"Bearer {owner_key['full_key']}"},
        )
        assert anonymous_response.status_code == 404

    async def test_failed_terminal_recovery_returns_generic_error_only(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Failed recovery key")
        job_id = str(uuid.uuid4())
        db_session.add(
            JobFinalization(
                job_id=job_id,
                user_id=user_id,
                owner_token="latex-worker-failed",
                owner_epoch=1,
                state="fenced",
                terminal_result="failed",
                failure_code="provider_failure",
                result_payload={"success": False, "error": "secret provider diagnostic"},
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        await db_session.commit()

        response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers={"Authorization": f"Bearer {created['full_key']}"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "failed"
        assert body["result"] is None
        assert body["error"] == "Job failed"
        assert "secret" not in response.text

    @pytest.mark.parametrize("terminal_state", ["fenced", "failed", "cancelled"])
    async def test_failed_recovery_never_resurrects_compilation_pdf(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        terminal_state: str,
    ):
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Fenced PDF key")
        job_id = str(uuid.uuid4())
        pdf_path = f"compilation/{job_id}/stale-owner/pdf"
        db_session.add_all(
            [
                JobFinalization(
                    job_id=job_id,
                    user_id=user_id,
                    owner_token="stale-owner",
                    owner_epoch=1,
                    state=terminal_state,
                    terminal_result="failed",
                    result_payload={"success": False},
                    pdf_path=pdf_path,
                    pdf_size=12,
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
                Compilation(
                    job_id=job_id,
                    user_id=user_id,
                    status="completed",
                    pdf_path=pdf_path,
                    pdf_size=12,
                ),
            ]
        )
        await db_session.commit()

        from app.services.job_result_recovery import recover_terminal_job

        recovered = await recover_terminal_job(db_session, job_id=job_id, user_id=user_id)
        assert recovered is not None
        assert recovered["pdf_path"] is None
        assert recovered["pdf_size"] is None
        response = await client.get(
            f"/api/v1/jobs/{job_id}/pdf",
            headers={"Authorization": f"Bearer {created['full_key']}"},
        )
        assert response.status_code == 404

    async def test_completed_recovery_without_durable_pdf_does_not_advertise_url(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="No PDF key")
        job_id = str(uuid.uuid4())
        db_session.add(
            JobFinalization(
                job_id=job_id,
                user_id=user_id,
                owner_token="latex-worker-no-pdf",
                owner_epoch=1,
                state="completed",
                terminal_result="completed",
                result_payload={"success": True, "pdf_job_id": job_id},
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        await db_session.commit()

        response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers={"Authorization": f"Bearer {created['full_key']}"},
        )
        assert response.status_code == 200
        assert response.json()["pdf_url"] is None

    async def test_completed_recovery_without_accepted_compilation_rejects_redis_pdf(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        import base64

        from app.core.redis import get_redis_client

        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Live recovery PDF key")
        job_id = str(uuid.uuid4())
        db_session.add(
            JobFinalization(
                job_id=job_id,
                user_id=user_id,
                owner_token="latex-worker-live-pdf",
                owner_epoch=1,
                state="completed",
                terminal_result="completed",
                result_payload={"success": True, "pdf_job_id": job_id},
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )
        await db_session.commit()
        redis = await get_redis_client()
        await redis.set(f"latexy:job:{job_id}:pdf", base64.b64encode(b"%PDF-1.7 live"), ex=60)
        # Neither state nor result is cached: the decision comes from the DB,
        # but this Redis-only artifact is still within its own retention TTL.
        response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers={"Authorization": f"Bearer {created['full_key']}"},
        )
        assert response.status_code == 200
        assert response.json()["pdf_url"] is None
        download = await client.get(
            f"/api/v1/jobs/{job_id}/pdf",
            headers={"Authorization": f"Bearer {created['full_key']}"},
        )
        assert download.status_code == 404

    async def test_unaccepted_candidate_pdf_is_not_public_through_redis(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        import base64

        from app.core.redis import get_redis_client
        from app.services.job_result_recovery import recover_terminal_job

        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Candidate artifact key")
        job_id = str(uuid.uuid4())
        candidate_path = f"compilation/{job_id}/candidate/pdf"
        db_session.add_all(
            [
                JobFinalization(
                    job_id=job_id,
                    user_id=user_id,
                    owner_token="latex-worker-candidate",
                    owner_epoch=1,
                    state="completed",
                    terminal_result="completed",
                    result_payload={"success": True, "pdf_job_id": job_id},
                    pdf_path=candidate_path,
                    pdf_size=12,
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
                Compilation(
                    job_id=job_id,
                    user_id=user_id,
                    status="completed",
                    pdf_path=candidate_path,
                    pdf_size=12,
                    artifact_branch="candidate",
                    artifact_accepted=False,
                ),
            ]
        )
        await db_session.commit()
        redis = await get_redis_client()
        await redis.set(
            f"latexy:job:{job_id}:pdf",
            base64.b64encode(b"%PDF-1.7 candidate"),
            ex=60,
        )

        recovered = await recover_terminal_job(db_session, job_id=job_id, user_id=user_id)
        assert recovered is not None
        assert recovered["pdf_path"] is None
        assert recovered["pdf_size"] is None

        headers = {"Authorization": f"Bearer {created['full_key']}"}
        status = await client.get(f"/api/v1/jobs/{job_id}", headers=headers)
        assert status.status_code == 200
        assert status.json()["pdf_url"] is None
        download = await client.get(f"/api/v1/jobs/{job_id}/pdf", headers=headers)
        assert download.status_code == 404

    @pytest.mark.parametrize("durable_state,expired", [
        ("pending", False), ("committing", False), ("completed", True),
    ])
    async def test_existing_nonrecoverable_durable_row_blocks_legacy_pdf_transport(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        durable_state: str,
        expired: bool,
    ):
        import base64

        from app.core.redis import get_redis_client
        from app.services.job_result_recovery import has_durable_job_record, recover_terminal_job

        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Nonterminal PDF fence")
        job_id = str(uuid.uuid4())
        db_session.add_all([
            JobFinalization(
                job_id=job_id,
                user_id=user_id,
                owner_token="latex-worker-unaccepted",
                owner_epoch=1,
                state=durable_state,
                terminal_result="completed" if durable_state == "completed" else None,
                result_payload={"success": True, "pdf_job_id": job_id},
                expires_at=datetime.now(timezone.utc) + (
                    -timedelta(seconds=1) if expired else timedelta(hours=1)
                ),
            ),
            Compilation(
                job_id=job_id,
                user_id=user_id,
                status="processing",
                artifact_branch="candidate",
                artifact_accepted=False,
                pdf_path=f"compilation/{job_id}/candidate/pdf",
                pdf_size=12,
            ),
        ])
        await db_session.commit()
        assert await recover_terminal_job(db_session, job_id=job_id, user_id=user_id) is None
        assert await has_durable_job_record(db_session, job_id=job_id) is True

        redis = await get_redis_client()
        for suffix, value in {
            "meta": {"job_id": job_id, "user_id": user_id},
            "state": {"status": "completed"},
            "result": {"success": True, "pdf_job_id": job_id},
        }.items():
            await redis.set(f"latexy:job:{job_id}:{suffix}", json.dumps(value), ex=60)
        await redis.set(f"latexy:job:{job_id}:pdf", base64.b64encode(b"%PDF-1.7 unaccepted"), ex=60)

        headers = {"Authorization": f"Bearer {created['full_key']}"}
        status = await client.get(f"/api/v1/jobs/{job_id}", headers=headers)
        assert status.status_code == 200
        assert status.json()["pdf_url"] is None
        download = await client.get(f"/api/v1/jobs/{job_id}/pdf", headers=headers)
        assert download.status_code == 404

    async def test_redis_result_without_live_pdf_does_not_advertise_url(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        from app.core.redis import get_redis_client

        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Expired PDF cache key")
        job_id = str(uuid.uuid4())
        redis = await get_redis_client()
        await redis.set(
            f"latexy:job:{job_id}:meta",
            json.dumps({"job_id": job_id, "user_id": user_id}),
            ex=60,
        )
        await redis.set(
            f"latexy:job:{job_id}:state",
            json.dumps({"status": "completed"}),
            ex=60,
        )
        await redis.set(
            f"latexy:job:{job_id}:result",
            json.dumps({"success": True, "pdf_job_id": job_id}),
            ex=60,
        )
        await redis.delete(f"latexy:job:{job_id}:pdf")

        response = await client.get(
            f"/api/v1/jobs/{job_id}",
            headers={"Authorization": f"Bearer {created['full_key']}"},
        )
        assert response.status_code == 200
        assert response.json()["pdf_url"] is None

    async def test_legacy_redis_only_job_can_still_serve_live_pdf(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        import base64

        from app.core.redis import get_redis_client

        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Redis-only compatibility key")
        job_id = str(uuid.uuid4())
        redis = await get_redis_client()
        await redis.set(
            f"latexy:job:{job_id}:meta",
            json.dumps({"job_id": job_id, "user_id": user_id}),
            ex=60,
        )
        await redis.set(f"latexy:job:{job_id}:state", json.dumps({"status": "completed"}), ex=60)
        await redis.set(
            f"latexy:job:{job_id}:result",
            json.dumps({"success": True, "pdf_job_id": job_id}),
            ex=60,
        )
        await redis.set(f"latexy:job:{job_id}:pdf", base64.b64encode(b"%PDF-1.7 redis-only"), ex=60)

        headers = {"Authorization": f"Bearer {created['full_key']}"}
        status = await client.get(f"/api/v1/jobs/{job_id}", headers=headers)
        assert status.status_code == 200
        assert status.json()["pdf_url"] == f"/api/v1/jobs/{job_id}/pdf"
        download = await client.get(f"/api/v1/jobs/{job_id}/pdf", headers=headers)
        assert download.status_code == 200
        assert download.content == b"%PDF-1.7 redis-only"

    async def test_pdf_recovery_uses_persisted_user_owned_object(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="PDF recovery key")
        job_id = str(uuid.uuid4())
        pdf_path = f"compilation/{job_id}/owner-token/pdf"
        db_session.add_all(
            [
                JobFinalization(
                    job_id=job_id,
                    user_id=user_id,
                    owner_token="latex-worker-pdf",
                    owner_epoch=1,
                    state="completed",
                    terminal_result="completed",
                    result_payload={"success": True, "pdf_job_id": job_id},
                    pdf_path=pdf_path,
                    pdf_size=12,
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                ),
                Compilation(
                    job_id=job_id,
                    user_id=user_id,
                    status="completed",
                    pdf_path=pdf_path,
                    pdf_size=12,
                    artifact_branch="draft",
                    artifact_accepted=True,
                ),
            ]
        )
        await db_session.commit()

        with patch(
            "app.services.storage_service.download_bytes",
            return_value=b"%PDF-1.7 durable",
        ):
            response = await client.get(
                f"/api/v1/jobs/{job_id}/pdf",
                headers={"Authorization": f"Bearer {created['full_key']}"},
            )
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/pdf"
        assert response.content.startswith(b"%PDF")

    async def test_create_key_returns_full_key_once_and_stores_only_hash(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)

        created = await _create_key(client, session_token)
        assert created["full_key"].startswith("lx_sk_")
        assert created["key_prefix"].startswith("lx_sk_")

        listed = await client.get(
            "/developer/keys",
            headers={"Authorization": f"Bearer {session_token}"},
        )
        assert listed.status_code == 200
        assert listed.headers["x-ratelimit-limit"]
        first = listed.json()[0]
        assert "full_key" not in first
        assert first["name"] == "My App"

        row = (
            await db_session.execute(
                select(DeveloperAPIKey).where(DeveloperAPIKey.user_id == user_id)
            )
        ).scalar_one()
        assert row.key_hash == hashlib.sha256(created["full_key"].encode("utf-8")).hexdigest()
        assert row.key_hash != created["full_key"]

        usage = await client.get(
            "/developer/usage",
            headers={"Authorization": f"Bearer {session_token}"},
        )
        assert usage.status_code == 200
        assert usage.headers["x-ratelimit-limit"] == str(get_developer_api_daily_limit("pro"))

    async def test_empty_scopes_are_rejected_instead_of_granting_all(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)

        for scopes in ([], ["   "]):
            response = await client.post(
                "/developer/keys",
                json={"name": "No scopes", "scopes": scopes},
                headers={"Authorization": f"Bearer {session_token}"},
            )
            assert response.status_code == 422

    async def test_whitespace_name_is_rejected_on_create_and_rename(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        headers = {"Authorization": f"Bearer {session_token}"}

        created = await client.post(
            "/developer/keys",
            json={"name": "   ", "scopes": ["ats"]},
            headers=headers,
        )
        assert created.status_code == 422

        valid = await client.post(
            "/developer/keys",
            json={"name": "Valid key", "scopes": ["ats"]},
            headers=headers,
        )
        assert valid.status_code == 201
        assert valid.json()["scopes"] == ["ats"]

        renamed = await client.patch(
            f"/developer/keys/{valid.json()['id']}",
            json={"name": "  "},
            headers=headers,
        )
        assert renamed.status_code == 422

    async def test_usage_history_uses_one_aggregate_read(
        self,
        db_session: AsyncSession,
    ):
        from app.services import developer_key_service as service_module

        fake_redis = AsyncMock()
        fake_redis.mget = AsyncMock(return_value=[b"1", b"0", b"2", None, b"4", b"0", b"3"])

        with patch.object(
            service_module,
            "get_redis_cache_client",
            new=AsyncMock(return_value=fake_redis),
        ):
            history = await service_module.developer_key_service.get_usage_history("user-1")

        assert [point["count"] for point in history] == [1, 0, 2, 0, 4, 0, 3]
        fake_redis.mget.assert_awaited_once()
        keys = fake_redis.mget.await_args.args[0]
        assert len(keys) == 7

    async def test_usage_history_cache_reuses_snapshot_until_invalidated(self):
        from app.services import developer_key_service as service_module

        service = service_module.developer_key_service
        user_id = f"cache-{uuid.uuid4()}"
        fake_redis = AsyncMock()
        fake_redis.mget = AsyncMock(return_value=[b"1", b"0", b"2", None, b"4", b"0", b"3"])
        try:
            with patch.object(
                service_module,
                "get_redis_cache_client",
                new=AsyncMock(return_value=fake_redis),
            ):
                first = await service.get_usage_history(user_id, ttl_seconds=5)
                second = await service.get_usage_history(user_id, ttl_seconds=5)
                assert second[0]["count"] == first[0]["count"] == 1

                # Callers cannot mutate the cached snapshot through a returned list.
                first[0]["count"] = 99
                third = await service.get_usage_history(user_id, ttl_seconds=5)
                assert third[0]["count"] == 1
                fake_redis.mget.assert_awaited_once()

                service.invalidate_usage_history(user_id)
                fourth = await service.get_usage_history(user_id, ttl_seconds=5)
                assert fourth[0]["count"] == 1
                assert fake_redis.mget.await_count == 2
        finally:
            service.invalidate_usage_history(user_id)

    async def test_usage_history_cache_expires_after_its_short_ttl(self):
        from app.services import developer_key_service as service_module

        service = service_module.developer_key_service
        user_id = f"ttl-{uuid.uuid4()}"
        fake_redis = AsyncMock()
        fake_redis.mget = AsyncMock(return_value=[b"1"] * 7)
        try:
            with patch.object(
                service_module,
                "get_redis_cache_client",
                new=AsyncMock(return_value=fake_redis),
            ):
                await service.get_usage_history(user_id, ttl_seconds=0.005)
                await asyncio.sleep(0.02)
                await service.get_usage_history(user_id, ttl_seconds=0.005)
            assert fake_redis.mget.await_count == 2
        finally:
            service.invalidate_usage_history(user_id)

    async def test_metered_request_invalidates_the_cached_usage_snapshot(self):
        from app.services import developer_key_service as service_module

        service = service_module.developer_key_service
        user_id = f"meter-{uuid.uuid4()}"
        fake_redis = AsyncMock()
        fake_redis.mget = AsyncMock(return_value=[b"1"] * 7)
        fake_redis.eval = AsyncMock(return_value=2)
        try:
            with patch.object(
                service_module,
                "get_redis_cache_client",
                new=AsyncMock(return_value=fake_redis),
            ):
                first = await service.get_usage_history(user_id, ttl_seconds=5)
                assert first[-1]["count"] == 1

                meter = await service.consume_rate_limit(user_id, "free")
                assert meter["count"] == 2

                fake_redis.mget.return_value = [b"2"] * 7
                second = await service.get_usage_history(user_id, ttl_seconds=5)
                assert second[-1]["count"] == 2
            assert fake_redis.mget.await_count == 2
        finally:
            service.invalidate_usage_history(user_id)

    async def test_usage_history_stays_within_one_round_trip_latency_budget(self):
        """Seven sequential 120 ms reads would be 840 ms; one MGET is ~120 ms."""
        from app.services import developer_key_service as service_module

        service = service_module.developer_key_service
        user_id = f"latency-{uuid.uuid4()}"

        async def _slow_mget(_keys):
            await asyncio.sleep(0.12)
            return [b"1"] * 7

        fake_redis = AsyncMock()
        fake_redis.mget = AsyncMock(side_effect=_slow_mget)
        try:
            with patch.object(
                service_module,
                "get_redis_cache_client",
                new=AsyncMock(return_value=fake_redis),
            ):
                started = time.perf_counter()
                history = await service.get_usage_history(user_id)
                elapsed = time.perf_counter() - started
            assert len(history) == 7
            assert fake_redis.mget.await_count == 1
            assert elapsed < 0.5, f"usage history exceeded the 500 ms budget: {elapsed:.3f}s"
        finally:
            service.invalidate_usage_history(user_id)

    async def test_usage_endpoint_reuses_cached_history_and_has_headers(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        from app.services import developer_key_service as service_module

        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        service = service_module.developer_key_service
        service.invalidate_usage_history(user_id)
        fake_redis = AsyncMock()
        fake_redis.mget = AsyncMock(return_value=[b"1", b"0", b"2", None, b"4", b"0", b"3"])
        try:
            with patch.object(
                service_module,
                "get_redis_cache_client",
                new=AsyncMock(return_value=fake_redis),
            ):
                first = await client.get(
                    "/developer/usage",
                    headers={"Authorization": f"Bearer {session_token}"},
                )
                second = await client.get(
                    "/developer/usage",
                    headers={"Authorization": f"Bearer {session_token}"},
                )
            assert first.status_code == second.status_code == 200
            assert [point["count"] for point in first.json()["history"]] == [1, 0, 2, 0, 4, 0, 3]
            assert second.json()["history"] == first.json()["history"]
            assert fake_redis.mget.await_count == 1
            expected_limit = str(get_developer_api_daily_limit("pro"))
            assert first.headers["x-ratelimit-limit"] == expected_limit
            assert first.headers["x-ratelimit-remaining"] == "997"
        finally:
            service.invalidate_usage_history(user_id)

    async def test_all_key_management_routes_expose_rate_limit_headers(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        headers = {"Authorization": f"Bearer {session_token}"}
        expected_limit = str(get_developer_api_daily_limit("pro"))

        created = await client.post(
            "/developer/keys",
            json={"name": "Header coverage", "scopes": ["ats"]},
            headers=headers,
        )
        assert created.status_code == 201
        assert created.headers["x-ratelimit-limit"] == expected_limit
        assert "x-ratelimit-remaining" in created.headers
        assert "ratelimit-limit" in created.headers

        renamed = await client.patch(
            f"/developer/keys/{created.json()['id']}",
            json={"name": "Header coverage renamed"},
            headers=headers,
        )
        assert renamed.status_code == 200
        assert renamed.headers["x-ratelimit-limit"] == expected_limit

        revoked = await client.delete(
            f"/developer/keys/{created.json()['id']}",
            headers=headers,
        )
        assert revoked.status_code == 204
        assert revoked.headers["x-ratelimit-limit"] == expected_limit
        assert "x-ratelimit-reset" in revoked.headers

    async def test_pdf_download_reads_usage_snapshot_once(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        """The PDF route used to read the usage counter twice per download."""
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Snapshot key")
        job_id = str(uuid.uuid4())
        snapshot = AsyncMock(
            return_value={
                "limit": get_developer_api_daily_limit("pro"),
                "count": 1,
                "remaining": get_developer_api_daily_limit("pro") - 1,
            }
        )

        with patch(
            "app.api.public_api_routes.developer_key_service.get_usage_snapshot",
            new=snapshot,
        ):
            response = await client.get(
                f"/api/v1/jobs/{job_id}/pdf",
                headers={"Authorization": f"Bearer {created['full_key']}"},
            )

        assert response.status_code == 404
        snapshot.assert_awaited_once()

    async def test_rate_limit_headers_are_exposed_on_success_and_429(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="free")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Header key")
        api_key = created["full_key"]

        fake_score = ATSScoreResult(
            overall_score=82.0,
            category_scores={"keywords": 80.0},
            recommendations=[],
            warnings=[],
            strengths=[],
            detailed_analysis={},
            processing_time=0.02,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        body = {
            "latex_content": r"\documentclass{article}\begin{document}Python engineer\end{document}",
            "job_description": "FastAPI developer",
        }

        with patch(
            "app.api.public_api_routes.ats_scoring_service.score_resume",
            new=AsyncMock(return_value=fake_score),
        ):
            first = await client.post(
                "/api/v1/ats/score",
                json=body,
                headers={"Authorization": f"Bearer {api_key}"},
            )
            assert first.status_code == 200
            assert first.headers["x-ratelimit-limit"] == "10"
            assert first.headers["x-ratelimit-remaining"] == "9"
            assert "x-ratelimit-reset" in first.headers

            for _ in range(9):
                allowed = await client.post(
                    "/api/v1/ats/score",
                    json=body,
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                assert allowed.status_code == 200

            blocked = await client.post(
                "/api/v1/ats/score",
                json=body,
                headers={"Authorization": f"Bearer {api_key}"},
            )
            assert blocked.status_code == 429, dict(blocked.headers)
            assert blocked.headers["retry-after"]
            assert blocked.headers["ratelimit-remaining"] == "0"

    async def test_rate_limit_blocks_eleventh_free_request(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="free")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Free key")
        api_key = created["full_key"]

        fake_score = ATSScoreResult(
            overall_score=82.0,
            category_scores={"keywords": 80.0},
            recommendations=["Add metrics"],
            warnings=[],
            strengths=["Clear structure"],
            detailed_analysis={},
            processing_time=0.02,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )

        with patch(
            "app.api.public_api_routes.ats_scoring_service.score_resume",
            new=AsyncMock(return_value=fake_score),
        ):
            for _ in range(10):
                response = await client.post(
                    "/api/v1/ats/score",
                    json={
                        "latex_content": r"\documentclass{article}\begin{document}Python engineer\end{document}",
                        "job_description": "FastAPI developer",
                    },
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                assert response.status_code == 200

            blocked = await client.post(
                "/api/v1/ats/score",
                json={
                    "latex_content": r"\documentclass{article}\begin{document}Python engineer\end{document}",
                    "job_description": "FastAPI developer",
                },
                headers={"Authorization": f"Bearer {api_key}"},
            )
            assert blocked.status_code == 429

    async def test_revoked_key_is_no_longer_valid_for_public_api(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        user_id, _ = await _create_user(db_session, plan="pro")
        session_token = await _create_session(db_session, user_id)
        created = await _create_key(client, session_token, name="Revoked key")

        revoke = await client.delete(
            f"/developer/keys/{created['id']}",
            headers={"Authorization": f"Bearer {session_token}"},
        )
        assert revoke.status_code == 204

        response = await client.post(
            "/api/v1/ats/score",
            json={
                "latex_content": r"\documentclass{article}\begin{document}Python engineer\end{document}",
                "job_description": "FastAPI developer",
            },
            headers={"Authorization": f"Bearer {created['full_key']}"},
        )
        assert response.status_code == 401

    async def test_user_cannot_revoke_another_users_key(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ):
        await _ensure_developer_api_schema(db_session)
        owner_id, _ = await _create_user(db_session, plan="pro")
        owner_session = await _create_session(db_session, owner_id)
        key = await _create_key(client, owner_session, name="Owner key")

        other_id, _ = await _create_user(db_session, plan="pro")
        other_session = await _create_session(db_session, other_id)

        response = await client.delete(
            f"/developer/keys/{key['id']}",
            headers={"Authorization": f"Bearer {other_session}"},
        )
        assert response.status_code == 404


@pytest.mark.asyncio
async def test_failed_terminal_exposes_typed_compiler_error(
    client: AsyncClient,
    db_session: AsyncSession,
):
    """R-D05: developer API results carry the compiler error class/message."""
    await _ensure_developer_api_schema(db_session)
    user_id, _ = await _create_user(db_session, plan="pro")
    session_token = await _create_session(db_session, user_id)
    created = await _create_key(client, session_token, name="Typed failure key")
    job_id = str(uuid.uuid4())
    db_session.add(
        Compilation(
            id=str(uuid.uuid4()),
            job_id=job_id,
            user_id=user_id,
            status="failed",
            error_class="engine",
            error_message="! Undefined control sequence.",
        )
    )
    db_session.add(
        JobFinalization(
            job_id=job_id,
            user_id=user_id,
            state="failed",
            terminal_result="failed",
            result_payload={"success": False, "error_code": "latex_error"},
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
    )
    await db_session.commit()

    response = await client.get(
        f"/api/v1/jobs/{job_id}",
        headers={"Authorization": f"Bearer {created['full_key']}"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["error_code"] == "latex_error"
    assert body["error_class"] == "engine"
    assert body["error_message"] == "! Undefined control sequence."
