"""PB-D03 regression: BYOK OpenAI keys must never use the platform proxy.

Every OpenAI SDK construction site must pass an explicit ``base_url``:

* platform key + OPENAI_BASE_URL   -> that configured base URL
* platform key + empty base URL    -> https://api.openai.com/v1
* BYOK key + OPENAI_BASE_URL       -> https://api.openai.com/v1
* BYOK key + empty base URL        -> https://api.openai.com/v1

The outbound constructor is monkeypatched, so no provider call is ever made.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

import app.services.llm_provider_service as provider_service
import app.workers.cover_letter_worker as cover_worker
import app.workers.llm_worker as llm_worker
import app.workers.orchestrator as orchestrator
from app.api import ai_routes
from app.core.config import settings
from app.core.openai_origin import (
    OFFICIAL_OPENAI_BASE_URL,
    is_platform_openai_key,
    resolve_openai_base_url,
)
from app.services.api_key_service import APIKeyService
from app.services.llm_provider_service import OpenAIProvider
from app.services.resume_engine.provider import SemanticProvider, resolve_provider
from app.workers import converter_worker

PLATFORM_KEY = "sk-platform-synthetic"
BYOK_KEY = "sk-byok-synthetic"
PLATFORM_BASE = "https://platform.example.test/v1"

ORIGIN_CASES = [
    pytest.param(PLATFORM_KEY, PLATFORM_BASE, PLATFORM_BASE, id="platform-with-base"),
    pytest.param(PLATFORM_KEY, "", OFFICIAL_OPENAI_BASE_URL, id="platform-empty-base"),
    pytest.param(BYOK_KEY, PLATFORM_BASE, OFFICIAL_OPENAI_BASE_URL, id="byok-with-platform-base"),
    pytest.param(BYOK_KEY, "", OFFICIAL_OPENAI_BASE_URL, id="byok-empty-base"),
]


def _configure(monkeypatch, api_key: str, base_url: str) -> None:
    monkeypatch.setattr(settings, "OPENAI_API_KEY", PLATFORM_KEY)
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", base_url)
    monkeypatch.setattr(settings, "OPENAI_MODEL", "gpt-4o-mini")
    monkeypatch.setattr(settings, "OPENAI_MAX_TOKENS", 1024)
    monkeypatch.setattr(settings, "OPENAI_TEMPERATURE", 0.2)
    monkeypatch.setattr(settings, "RESUME_COMPACT_PATCHES_ENABLED", False)


def _stream(text: str, tokens_total: int = 12):
    for char in text:
        chunk = MagicMock()
        chunk.usage = None
        chunk.choices = [MagicMock()]
        chunk.choices[0].delta.content = char
        chunk.choices[0].finish_reason = None
        yield chunk
    usage = MagicMock()
    usage.usage = MagicMock(total_tokens=tokens_total)
    usage.choices = []
    yield usage


VALID_LATEX = r"\documentclass{article}\begin{document}Resume\end{document}"
DELIMITED = (
    "<<<LATEX>>>" + VALID_LATEX + "<<<END_LATEX>>>"
    "<<<CHANGES>>>[]<<<END_CHANGES>>>"
)


# ── Central helper ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(("api_key", "base_url", "expected"), ORIGIN_CASES)
def test_origin_helper_matrix(monkeypatch, api_key, base_url, expected):
    _configure(monkeypatch, api_key, base_url)
    assert resolve_openai_base_url(api_key) == expected


def test_platform_key_comparison_is_exact_and_never_blank(monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_API_KEY", PLATFORM_KEY)
    assert is_platform_openai_key(PLATFORM_KEY) is True
    assert is_platform_openai_key(PLATFORM_KEY + "-other") is False
    assert is_platform_openai_key("") is False
    assert is_platform_openai_key(None) is False


# ── Resume engine ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("api_key", "base_url", "expected"), ORIGIN_CASES)
def test_resume_engine_client_pins_origin(monkeypatch, api_key, base_url, expected):
    _configure(monkeypatch, api_key, base_url)
    monkeypatch.setattr(
        settings,
        "RESUME_ENGINE_MODEL_PRICING",
        {
            "openai:gpt-4o-mini": {"input_per_million": 0.15, "output_per_million": 0.60},
            "openai_compatible:gpt-4o-mini": {"input_per_million": 0.15, "output_per_million": 0.60},
            "gemini:gpt-4o-mini": {"input_per_million": 0.15, "output_per_million": 0.60},
        },
    )
    spec = resolve_provider(api_key, "gpt-4o-mini")
    construction = {}

    def factory(**kwargs):
        construction.update(kwargs)
        return MagicMock()

    provider = SemanticProvider(
        spec=spec,
        api_key=api_key,
        ledger=MagicMock(),
        deadline=1.0,
        cancelled=lambda: False,
        owner_scope="origin-test",
        client_factory=factory,
    )
    provider._client(1.0)  # noqa: SLF001 - asserting the shared construction path
    assert construction["base_url"] == expected
    assert construction["api_key"] == api_key


@pytest.mark.parametrize(("api_key", "base_url", "_expected"), ORIGIN_CASES)
def test_resume_engine_explicit_openai_provider_never_inherits_platform_proxy(
    monkeypatch, api_key, base_url, _expected
):
    _configure(monkeypatch, api_key, base_url)
    spec = resolve_provider(api_key, "gpt-4o-mini", selected_provider="openai")
    construction = {}

    def factory(**kwargs):
        construction.update(kwargs)
        return MagicMock()

    provider = SemanticProvider(
        spec=spec,
        api_key=api_key,
        ledger=MagicMock(),
        deadline=1.0,
        cancelled=lambda: False,
        owner_scope="origin-test",
        client_factory=factory,
    )
    provider._client(1.0)  # noqa: SLF001
    # An explicitly selected OpenAI provider is a BYOK-only path and must never
    # inherit the platform proxy, even if the caller happens to pass the platform key.
    assert construction["base_url"] == OFFICIAL_OPENAI_BASE_URL


# ── LLM provider service ─────────────────────────────────────────────────────


@pytest.mark.parametrize(("api_key", "base_url", "expected"), ORIGIN_CASES)
def test_llm_provider_service_pins_origin(monkeypatch, api_key, base_url, expected):
    _configure(monkeypatch, api_key, base_url)
    constructor = MagicMock()
    monkeypatch.setattr(provider_service, "AsyncOpenAI", constructor)

    OpenAIProvider(api_key)

    assert constructor.call_args.kwargs["base_url"] == expected
    assert constructor.call_args.kwargs["api_key"] == api_key


def _validation_error(kind: str) -> Exception:
    request = httpx.Request("GET", "https://api.openai.com/v1/models")
    response = httpx.Response(
        {"invalid_key": 401, "forbidden": 403, "bad_request": 400, "rate_limit": 429}[kind],
        request=request,
    )
    error_class = {
        "invalid_key": openai.AuthenticationError,
        "forbidden": openai.PermissionDeniedError,
        "bad_request": openai.BadRequestError,
        "rate_limit": openai.RateLimitError,
    }[kind]
    return error_class("provider rejected synthetic key", response=response, body={})


@pytest.mark.parametrize("kind", ["invalid_key", "forbidden", "bad_request", "rate_limit"])
@pytest.mark.asyncio
async def test_rejected_byok_validation_is_typed_rejected(monkeypatch, kind):
    _configure(monkeypatch, BYOK_KEY, PLATFORM_BASE)
    client = SimpleNamespace(models=SimpleNamespace(list=AsyncMock(side_effect=_validation_error(kind))))
    monkeypatch.setattr(provider_service, "AsyncOpenAI", MagicMock(return_value=client))

    provider = OpenAIProvider(BYOK_KEY)

    assert await provider.validate_api_key() is False
    assert provider.last_validation_error["kind"] == "rejected"


@pytest.mark.asyncio
async def test_byok_validate_endpoint_path_returns_rejected_kind(monkeypatch):
    _configure(monkeypatch, BYOK_KEY, PLATFORM_BASE)
    client = SimpleNamespace(
        models=SimpleNamespace(list=AsyncMock(side_effect=_validation_error("invalid_key")))
    )
    monkeypatch.setattr(provider_service, "AsyncOpenAI", MagicMock(return_value=client))

    result = await APIKeyService().validate_api_key("openai", BYOK_KEY)

    assert result["valid"] is False
    assert result["error_kind"] == "rejected"


@pytest.mark.asyncio
async def test_unexpected_validation_failure_stays_unknown(monkeypatch):
    _configure(monkeypatch, BYOK_KEY, PLATFORM_BASE)
    client = SimpleNamespace(models=SimpleNamespace(list=AsyncMock(side_effect=RuntimeError("boom"))))
    monkeypatch.setattr(provider_service, "AsyncOpenAI", MagicMock(return_value=client))

    provider = OpenAIProvider(BYOK_KEY)

    assert await provider.validate_api_key() is False
    assert provider.last_validation_error["kind"] == "unknown"


# ── AI route client factory ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("resolved", "expected"),
    [
        (ai_routes.ResolvedAIKey(PLATFORM_KEY, False), PLATFORM_BASE),
        (ai_routes.ResolvedAIKey(BYOK_KEY, True), OFFICIAL_OPENAI_BASE_URL),
    ],
)
def test_ai_routes_client_factory_pins_origin(monkeypatch, resolved, expected):
    _configure(monkeypatch, resolved.key, PLATFORM_BASE)
    constructor = MagicMock()
    monkeypatch.setattr(ai_routes.openai, "AsyncOpenAI", constructor)

    ai_routes._openai_client(resolved)

    assert constructor.call_args.kwargs["base_url"] == expected


# ── Workers ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("api_key", "base_url", "expected"), ORIGIN_CASES)
def test_llm_worker_pins_origin(monkeypatch, api_key, base_url, expected):
    _configure(monkeypatch, api_key, base_url)
    user_key = None if api_key == PLATFORM_KEY else api_key
    constructor = MagicMock()
    constructor.return_value.chat.completions.create.return_value = _stream(DELIMITED)

    with (
        patch.object(llm_worker, "get_worker_redis", return_value=MagicMock()),
        patch.object(llm_worker, "admit_worker", return_value=True),
        patch.object(llm_worker, "is_cancelled", return_value=False),
        patch.object(llm_worker, "publish_event"),
        patch.object(llm_worker, "publish_job_result", return_value=True),
        patch.object(llm_worker, "record_llm_attempt_best_effort"),
        patch.object(llm_worker.openai, "OpenAI", constructor),
    ):
        llm_worker.optimize_resume_task(
            VALID_LATEX,
            "Python role",
            job_id=str(uuid.uuid4()),
            user_api_key=user_key,
        )

    assert constructor.call_args.kwargs["base_url"] == expected
    assert constructor.call_args.kwargs["api_key"] == api_key


@pytest.mark.parametrize(("api_key", "base_url", "expected"), ORIGIN_CASES)
def test_cover_letter_worker_pins_origin(monkeypatch, api_key, base_url, expected):
    _configure(monkeypatch, api_key, base_url)
    user_key = None if api_key == PLATFORM_KEY else api_key
    constructor = MagicMock()
    constructor.return_value.chat.completions.create.return_value = _stream(DELIMITED)

    with (
        patch.object(cover_worker, "get_worker_redis", return_value=MagicMock()),
        patch.object(cover_worker, "admit_worker", return_value=True),
        patch.object(cover_worker, "is_cancelled", return_value=False),
        patch.object(cover_worker, "publish_event"),
        patch.object(cover_worker, "publish_job_result", return_value=True),
        patch.object(cover_worker, "record_llm_attempt_best_effort"),
        patch.object(cover_worker, "_save_cover_letter_content"),
        patch.object(cover_worker.openai, "OpenAI", constructor),
    ):
        cover_worker.generate_cover_letter_task(
            VALID_LATEX,
            "Python role",
            job_id=str(uuid.uuid4()),
            cover_letter_id=None,
            user_api_key=user_key,
        )

    assert constructor.call_args.kwargs["base_url"] == expected
    assert constructor.call_args.kwargs["api_key"] == api_key


@pytest.mark.parametrize(("api_key", "base_url", "expected"), ORIGIN_CASES)
def test_converter_worker_pins_origin(monkeypatch, api_key, base_url, expected):
    _configure(monkeypatch, api_key, base_url)
    user_key = None if api_key == PLATFORM_KEY else api_key
    client = MagicMock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=VALID_LATEX))],
        usage=SimpleNamespace(total_tokens=10),
    )
    constructor = MagicMock(return_value=client)

    with (
        patch.object(converter_worker, "get_worker_redis", return_value=MagicMock()),
        patch.object(converter_worker, "admit_worker", return_value=True),
        patch.object(converter_worker, "publish_event"),
        patch.object(converter_worker, "publish_job_result", return_value=True),
        patch.object(converter_worker, "is_cancelled", return_value=False),
        patch.object(converter_worker, "refund_quota_once"),
        patch.object(converter_worker, "clear_quota_refund_receipt"),
        patch.object(converter_worker, "stop_lease_heartbeat"),
        patch.object(converter_worker, "clear_current_owner"),
        patch.object(converter_worker.openai, "OpenAI", constructor),
    ):
        converter_worker.convert_document_task.apply(
            kwargs={
                "extracted_data": {"raw_text": "Synthetic resume"},
                "source_format": "text",
                "job_id": str(uuid.uuid4()),
                "user_api_key": user_key,
            },
            throw=True,
        ).get()

    assert constructor.call_args.kwargs["base_url"] == expected
    assert constructor.call_args.kwargs["api_key"] == api_key


@pytest.mark.parametrize(("api_key", "base_url", "expected"), ORIGIN_CASES)
def test_orchestrator_pins_origin(monkeypatch, api_key, base_url, expected):
    _configure(monkeypatch, api_key, base_url)
    constructor = MagicMock()
    constructor.return_value.chat.completions.create.return_value = _stream(DELIMITED)

    with (
        patch.object(orchestrator, "publish_event"),
        patch.object(orchestrator, "is_cancelled", return_value=False),
        patch.object(orchestrator.openai, "OpenAI", constructor),
    ):
        latex, changes, tokens, _ = orchestrator._run_llm_stage(
            str(uuid.uuid4()),
            VALID_LATEX,
            "Python role",
            "balanced",
            api_key,
        )

    assert latex == VALID_LATEX
    assert changes == []
    assert tokens == 12
    assert constructor.call_args.kwargs["base_url"] == expected
    assert constructor.call_args.kwargs["api_key"] == api_key
