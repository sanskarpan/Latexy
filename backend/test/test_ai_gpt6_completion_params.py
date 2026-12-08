"""Regression: GPT-6 routes must send max_completion_tokens, not max_tokens."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient


def _text_response(content: str) -> MagicMock:
    choice = MagicMock()
    choice.message.content = content
    response = MagicMock()
    response.choices = [choice]
    return response


def _json_response(payload: dict) -> MagicMock:
    return _text_response(json.dumps(payload))


PHRASES = [
    {
        "text": "Engineered scalable services that improved request throughput across multiple regions.",
        "signals": ["technical_depth", "high_impact"],
    },
    {
        "text": "Led cross-functional delivery of platform initiatives while mentoring engineers.",
        "signals": ["leadership", "high_impact"],
    },
    {
        "text": "Optimized distributed-system reliability to sustain uptime for critical workflows.",
        "signals": ["technical_depth", "ats_friendly"],
    },
    {
        "text": "Automated deployment controls that reduced release lead time without weakening quality.",
        "signals": ["high_impact", "technical_depth"],
    },
    {
        "text": "Directed architecture reviews that aligned product teams around resilient standards.",
        "signals": ["leadership", "technical_depth"],
    },
    {
        "text": "Established observability practices that shortened incident recovery for core services.",
        "signals": ["ats_friendly", "high_impact"],
    },
    {
        "text": "Delivered cloud-efficiency improvements while maintaining service objectives.",
        "signals": ["high_impact", "technical_depth"],
    },
    {
        "text": "Partnered with product leaders to translate customer needs into measurable outcomes.",
        "signals": ["leadership", "ats_friendly"],
    },
]


def _settings(mock: MagicMock) -> None:
    mock.OPENAI_API_KEY = "sk-test-dummy"
    mock.OPENAI_MODEL = "gpt-6-luna"
    mock.RATE_LIMIT_ENABLED = False


@pytest.mark.asyncio
async def test_generate_latex_uses_gpt6_completion_params(
    client: AsyncClient,
    pro_auth_headers: dict,
) -> None:
    provider = AsyncMock()
    provider.chat.completions.create = AsyncMock(return_value=_text_response("\\section{Skills}"))
    with (
        patch("app.api.ai_routes.settings") as settings,
        patch("app.api.ai_routes.openai.AsyncOpenAI", return_value=provider),
        patch("app.api.ai_routes.cache_manager.get", new=AsyncMock(return_value=None)),
        patch("app.api.ai_routes.cache_manager.set", new=AsyncMock()),
    ):
        _settings(settings)
        response = await client.post(
            "/ai/generate-latex",
            headers=pro_auth_headers,
            json={"intent": "Create a skills section"},
        )

    assert response.status_code == 200, response.text
    kwargs = provider.chat.completions.create.call_args.kwargs
    assert kwargs["max_completion_tokens"] == 2000
    assert "max_tokens" not in kwargs
    assert "temperature" not in kwargs


@pytest.mark.asyncio
async def test_generate_math_uses_gpt6_completion_params(
    client: AsyncClient,
    pro_auth_headers: dict,
) -> None:
    provider = AsyncMock()
    provider.chat.completions.create = AsyncMock(
        return_value=_json_response({"latex": "x^{2} + y^{2} = z^{2}"})
    )
    with (
        patch("app.api.ai_routes.settings") as settings,
        patch("app.api.ai_routes.openai.AsyncOpenAI", return_value=provider),
        patch("app.api.ai_routes.cache_manager.get", new=AsyncMock(return_value=None)),
        patch("app.api.ai_routes.cache_manager.set", new=AsyncMock()),
    ):
        _settings(settings)
        response = await client.post(
            "/ai/generate-math",
            headers=pro_auth_headers,
            json={"math_text": "x squared plus y squared equals z squared"},
        )

    assert response.status_code == 200, response.text
    kwargs = provider.chat.completions.create.call_args.kwargs
    assert kwargs["max_completion_tokens"] == 2000
    assert "max_tokens" not in kwargs
    assert "temperature" not in kwargs


@pytest.mark.asyncio
async def test_phrase_library_uses_gpt6_completion_params(
    client: AsyncClient,
    pro_auth_headers: dict,
) -> None:
    provider = AsyncMock()
    provider.chat.completions.create = AsyncMock(
        return_value=_json_response({"phrases": PHRASES})
    )
    with (
        patch("app.api.ai_routes.settings") as settings,
        patch("app.api.ai_routes.openai.AsyncOpenAI", return_value=provider),
        patch("app.api.ai_routes.cache_manager.get", new=AsyncMock(return_value=None)),
        patch("app.api.ai_routes.cache_manager.set", new=AsyncMock()),
    ):
        _settings(settings)
        response = await client.post(
            "/ai/phrase-library",
            headers=pro_auth_headers,
            json={
                "job_title": "Platform Engineer",
                "seniority": "senior",
                "industry": "Technology",
                "skill_category": "Distributed Systems",
                "count": 8,
            },
        )

    assert response.status_code == 200, response.text
    kwargs = provider.chat.completions.create.call_args.kwargs
    assert kwargs["max_completion_tokens"] == 1800
    assert "max_tokens" not in kwargs
    assert "temperature" not in kwargs
