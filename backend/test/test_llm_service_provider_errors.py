"""Direct /optimize provider policy: typed errors and transient-only retries."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

from app.models.llm_schemas import OptimizationRequest
from app.services import llm_service as llm_module
from app.services.llm_service import LLMService

REQUEST = httpx.Request("POST", "https://provider.example.test/v1/chat/completions")
VALID_LATEX = r"\documentclass{article}\begin{document}Jane Smith\end{document}"


class _Encoding:
    @staticmethod
    def encode(text):
        return text.split()


def _service() -> LLMService:
    service = LLMService.__new__(LLMService)
    service.encoding = _Encoding()
    service.client = MagicMock()
    service.client.chat.completions.create = AsyncMock()
    return service


def _completion(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(total_tokens=42, prompt_tokens=30, completion_tokens=12),
    )


def _status_error(cls, status: int, headers: dict | None = None):
    return cls(
        "synthetic provider failure",
        response=httpx.Response(status, request=REQUEST, headers=headers or {}),
        body=None,
    )


def _delimited() -> str:
    return (
        "<<<LATEX>>>\n"
        + VALID_LATEX
        + "\n<<<END_LATEX>>>\n<<<CHANGES>>>\n"
        + json.dumps([{"section": "summary", "change_type": "modified", "reason": "clarity"}])
        + "\n<<<END_CHANGES>>>"
    )


@pytest.mark.asyncio
async def test_direct_optimize_retries_transient_429_then_returns_success():
    service = _service()
    service.client.chat.completions.create.side_effect = [
        _status_error(openai.RateLimitError, 429, headers={"retry-after": "0"}),
        _completion(_delimited()),
    ]
    with (
        patch.object(llm_module.settings, "OPENAI_API_KEY", "synthetic-key"),
        patch.object(llm_module.asyncio, "sleep", new=AsyncMock()) as sleep,
        patch.object(llm_module, "record_llm_call"),
    ):
        response = await service.optimize_resume(
            OptimizationRequest(latex_content=VALID_LATEX, job_description="Python role")
        )

    assert response.success is True
    assert service.client.chat.completions.create.await_count == 2
    sleep.assert_awaited_once()
    assert response.error_code is None


@pytest.mark.asyncio
async def test_direct_optimize_does_not_retry_deterministic_400():
    service = _service()
    service.client.chat.completions.create.side_effect = [
        _status_error(openai.BadRequestError, 400),
    ]
    with (
        patch.object(llm_module.settings, "OPENAI_API_KEY", "synthetic-key"),
        patch.object(llm_module.asyncio, "sleep", new=AsyncMock()) as sleep,
        patch.object(llm_module, "record_llm_call"),
    ):
        response = await service.optimize_resume(
            OptimizationRequest(latex_content=VALID_LATEX, job_description="Python role")
        )

    assert response.success is False
    assert response.error_code == "llm_invalid_request"
    assert response.error_class == "invalid_request"
    assert response.retryable is False
    assert service.client.chat.completions.create.await_count == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_optimize_exhausted_server_errors_return_typed_provider_error():
    service = _service()
    service.client.chat.completions.create.side_effect = [
        _status_error(openai.InternalServerError, 503),
        _status_error(openai.InternalServerError, 503),
        _status_error(openai.InternalServerError, 503),
    ]
    with (
        patch.object(llm_module.settings, "OPENAI_API_KEY", "synthetic-key"),
        patch.object(llm_module.asyncio, "sleep", new=AsyncMock()) as sleep,
        patch.object(llm_module, "record_llm_call"),
    ):
        response = await service.optimize_resume(
            OptimizationRequest(latex_content=VALID_LATEX, job_description="Python role")
        )

    assert response.success is False
    assert response.error_code == "llm_provider_error"
    assert response.error_class == "provider_error"
    assert response.retryable is True
    assert service.client.chat.completions.create.await_count == 3
    assert sleep.await_count == 2
