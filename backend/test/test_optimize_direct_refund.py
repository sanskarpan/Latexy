"""Direct POST /optimize: typed failures and exactly-once quota compensation.

The provider is always mocked here; no paid call is made. The tests assert the
endpoint's money contract around the synchronous optimize path, complementing
the service-level retry tests in ``test_llm_service_provider_errors.py`` and the
worker-level event/refund tests in ``test_llm_worker.py``.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.llm_schemas import OptimizationResponse
from app.services.entitlement_service import entitlement_service

VALID_LATEX = r"""
\documentclass[letterpaper,11pt]{article}
\begin{document}
\section*{Skills}
Python, TypeScript, Docker
\end{document}
"""

JOB_DESCRIPTION = "Backend engineer requiring Python and Docker"


async def _create_user(db: AsyncSession) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, email_verified, subscription_plan, "
            "subscription_status, trial_used) "
            "VALUES (:id, :email, 'Direct Optimize User', true, 'free', 'active', false)"
        ),
        {
            "id": user_id,
            "email": f"test_{user_id.replace('-', '')}@example.com",
        },
    )
    await db.commit()
    return user_id


async def _headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_{uuid.uuid4().hex}"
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
    return {"Authorization": f"Bearer {token}"}


def _fake_llm(result=None, *, error: Exception | None = None):
    fake = SimpleNamespace()
    fake.is_available = lambda: True

    async def _optimize(_request):
        if error is not None:
            raise error
        return result

    fake.optimize_resume = _optimize
    return fake


def _success() -> OptimizationResponse:
    return OptimizationResponse(
        success=True,
        original_latex=VALID_LATEX,
        optimized_latex=VALID_LATEX.replace("Python", "Python (advanced)"),
        job_description=JOB_DESCRIPTION,
        tokens_used=120,
        model_used="synthetic-model",
    )


def _typed_failure() -> OptimizationResponse:
    return OptimizationResponse(
        success=False,
        original_latex=VALID_LATEX,
        job_description=JOB_DESCRIPTION,
        error_message="The AI provider rejected this optimization request.",
        error_code="llm_invalid_request",
        error_class="invalid_request",
        retryable=False,
    )


async def _optimizations_used(user_id: str) -> int:
    snapshot = await entitlement_service.quota_snapshot(user_id, "free")
    return int(snapshot["dimensions"]["optimizations"]["used"])


@pytest.mark.asyncio
async def test_direct_optimize_success_charges_once_and_never_refunds(
    client: AsyncClient, db_session: AsyncSession
):
    user_id = await _create_user(db_session)
    headers = await _headers(db_session, user_id)
    with (
        patch("app.api.routes.llm_service", _fake_llm(_success())),
        patch.object(
            entitlement_service,
            "refund_quota",
            new=AsyncMock(wraps=entitlement_service.refund_quota),
        ) as refund,
    ):
        response = await client.post(
            "/optimize",
            json={
                "latex_content": VALID_LATEX,
                "job_description": JOB_DESCRIPTION,
            },
            headers=headers,
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["optimized_latex"]
    assert body["error_code"] is None
    refund.assert_not_awaited()
    assert await _optimizations_used(user_id) == 1


@pytest.mark.asyncio
async def test_direct_optimize_typed_failure_refunds_exactly_once(
    client: AsyncClient, db_session: AsyncSession
):
    user_id = await _create_user(db_session)
    headers = await _headers(db_session, user_id)
    with (
        patch("app.api.routes.llm_service", _fake_llm(_typed_failure())),
        patch.object(
            entitlement_service,
            "refund_quota",
            new=AsyncMock(wraps=entitlement_service.refund_quota),
        ) as refund,
    ):
        response = await client.post(
            "/optimize",
            json={
                "latex_content": VALID_LATEX,
                "job_description": JOB_DESCRIPTION,
            },
            headers=headers,
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is False
    assert body["error_code"] == "llm_invalid_request"
    assert body["error_class"] == "invalid_request"
    assert body["retryable"] is False
    refund.assert_awaited_once()
    assert await _optimizations_used(user_id) == 0


@pytest.mark.asyncio
async def test_direct_optimize_unexpected_exception_refunds_exactly_once(
    client: AsyncClient, db_session: AsyncSession
):
    """The old 500 path must still return the unit exactly once."""
    user_id = await _create_user(db_session)
    headers = await _headers(db_session, user_id)
    with (
        patch(
            "app.api.routes.llm_service",
            _fake_llm(error=RuntimeError("synthetic optimize crash")),
        ),
        patch.object(
            entitlement_service,
            "refund_quota",
            new=AsyncMock(wraps=entitlement_service.refund_quota),
        ) as refund,
    ):
        response = await client.post(
            "/optimize",
            json={
                "latex_content": VALID_LATEX,
                "job_description": JOB_DESCRIPTION,
            },
            headers=headers,
        )

    assert response.status_code == 500
    refund.assert_awaited_once()
    assert await _optimizations_used(user_id) == 0
