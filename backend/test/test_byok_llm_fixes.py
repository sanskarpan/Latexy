"""
Tests for the byok-llm bug-fix pass.

Covers:
  - Per-model cost accounting (not a fixed per-provider constant)
  - MultiProviderLLMService.generate fallback is OFF by default and, when on,
    scoped to the SAME user's providers (no cross-tenant key/billing leakage)
  - remove_provider drops the stale usage_stats entry
  - ai_routes platform-key fallback resolution + rate-limit gating
  - byok endpoint auth gating (/validate auth, /system/health admin) and the
    /generate stream=true rejection
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from pydantic import ValidationError

import app.api.ai_routes as air
from app.api.byok_routes import (
    AddAPIKeyRequest,
    GenerateWithProviderRequest,
    ValidateAPIKeyRequest,
)
from app.services.llm_provider_service import (
    AnthropicProvider,
    BaseLLMProvider,
    LLMRequest,
    LLMResponse,
    MultiProviderLLMService,
    OpenAIProvider,
    ProviderCapabilities,
)

_USAGE = {"prompt_tokens": 1000, "completion_tokens": 1000, "total_tokens": 2000}


# ── Fake provider for service-level tests ────────────────────────────────────


class _FakeProvider(BaseLLMProvider):
    def __init__(self, api_key: str, *, fail: bool = False, tag: str = "x"):
        super().__init__(api_key)
        self._fail = fail
        self._tag = tag

    async def generate(self, request: LLMRequest) -> LLMResponse:
        if self._fail:
            raise RuntimeError("boom")
        return LLMResponse(
            content=self._tag,
            model=request.model,
            provider=self._tag,
            usage=dict(_USAGE),
            cost=0.0,
            latency=0.0,
            finish_reason="stop",
        )

    async def validate_api_key(self) -> bool:
        return True

    def get_capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(1000, True, False, False, 0.5, 0.5, 1, 1)

    def get_available_models(self):
        return ["m"]


# ── Per-model cost accounting (#8) ───────────────────────────────────────────


class TestPerModelPricing:
    def test_openai_cost_varies_by_model(self):
        p = OpenAIProvider("sk-test")
        mini = p.calculate_cost(_USAGE, "gpt-4o-mini")
        turbo = p.calculate_cost(_USAGE, "gpt-4-turbo")
        assert mini < turbo, "cheap model must not be billed at gpt-4-turbo rates"
        assert mini == pytest.approx(0.00015 + 0.0006)
        assert turbo == pytest.approx(0.01 + 0.03)

    def test_anthropic_opus_costs_more_than_haiku(self):
        a = AnthropicProvider("sk-test")
        opus = a.calculate_cost(_USAGE, "claude-3-opus-20240229")
        haiku = a.calculate_cost(_USAGE, "claude-3-haiku-20240307")
        assert opus > haiku

    def test_unknown_model_is_explicitly_unpriced(self):
        p = OpenAIProvider("sk-test")
        cost = p.calculate_cost(_USAGE, "some-future-model-2030")
        assert cost == 0
        assert p.get_model_pricing("some-future-model-2030") is None

    @pytest.mark.asyncio
    async def test_openai_gpt6_uses_max_completion_tokens_without_temperature(self):
        p = OpenAIProvider("sk-test")
        create = AsyncMock(return_value=SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="ok"), finish_reason="stop"
            )],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3),
            model="gpt-6-luna",
        ))
        p.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

        await p.generate(LLMRequest(
            messages=[], model="gpt-6-luna", max_tokens=600, temperature=0.4
        ))

        kwargs = create.call_args.kwargs
        assert kwargs["max_completion_tokens"] == 600
        assert "max_tokens" not in kwargs
        assert "temperature" not in kwargs

    @pytest.mark.asyncio
    async def test_openrouter_prefixed_gpt6_uses_max_completion_tokens(self):
        p = OpenAIProvider("sk-or-test")
        create = AsyncMock(return_value=SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="ok"), finish_reason="stop"
            )],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3),
            model="openai/gpt-6-luna",
        ))
        p.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

        await p.generate(LLMRequest(
            messages=[], model="openai/gpt-6-luna", max_tokens=600, temperature=0.4
        ))

        kwargs = create.call_args.kwargs
        assert kwargs["max_completion_tokens"] == 600
        assert "max_tokens" not in kwargs
        assert "temperature" not in kwargs

    @pytest.mark.asyncio
    async def test_openai_legacy_model_keeps_max_tokens_and_temperature(self):
        p = OpenAIProvider("sk-test")
        create = AsyncMock(return_value=SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="ok"), finish_reason="stop"
            )],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3),
            model="gpt-4o-mini",
        ))
        p.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

        await p.generate(LLMRequest(
            messages=[], model="gpt-4o-mini", max_tokens=600, temperature=0.4
        ))

        kwargs = create.call_args.kwargs
        assert kwargs["max_tokens"] == 600
        assert kwargs["temperature"] == 0.4
        assert "max_completion_tokens" not in kwargs

    async def test_anthropic_validation_uses_auth_only_models_endpoint(self, monkeypatch):
        provider = AnthropicProvider("sk-ant-test")

        class Response:
            status_code = 200

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def get(self, url, **_kwargs):
                assert url == "https://api.anthropic.com/v1/models"
                return Response()

            async def post(self, *_args, **_kwargs):
                raise AssertionError("validation must not buy an inference request")

        monkeypatch.setattr("app.services.llm_provider_service.httpx.AsyncClient", Client)
        assert await provider.validate_api_key() is True


# ── Fallback scoping (#5) + usage_stats cleanup (#18) ────────────────────────


class TestGenerateFallbackScoping:
    @pytest.mark.asyncio
    async def test_fallback_off_by_default(self):
        svc = MultiProviderLLMService()
        svc.add_provider("openai_userA", _FakeProvider("k", fail=True, tag="A"))
        svc.add_provider("anthropic_userA", _FakeProvider("k", fail=False, tag="A2"))
        req = LLMRequest(messages=[], model="m", user_id="userA")
        with pytest.raises(RuntimeError):
            await svc.generate(req, provider_name="openai_userA")

    @pytest.mark.asyncio
    async def test_fallback_scoped_to_same_user(self):
        svc = MultiProviderLLMService()
        svc.add_provider("openai_userA", _FakeProvider("k", fail=True, tag="A"))
        svc.add_provider("anthropic_userA", _FakeProvider("k", fail=False, tag="A2"))
        svc.add_provider("openai_userB", _FakeProvider("k", fail=False, tag="B"))
        req = LLMRequest(messages=[], model="m", user_id="userA")
        resp = await svc.generate(req, provider_name="openai_userA", fallback=True)
        assert resp.provider == "A2", "must fall back only to the SAME user's provider"

    @pytest.mark.asyncio
    async def test_no_cross_user_fallback(self):
        svc = MultiProviderLLMService()
        svc.add_provider("openai_userA", _FakeProvider("k", fail=True, tag="A"))
        svc.add_provider("openai_userB", _FakeProvider("k", fail=False, tag="B"))
        req = LLMRequest(messages=[], model="m", user_id="userA")
        with pytest.raises(RuntimeError):
            # userB's key must never be used to serve userA's request
            await svc.generate(req, provider_name="openai_userA", fallback=True)

    def test_remove_provider_drops_usage_stats(self):
        svc = MultiProviderLLMService()
        svc.add_provider("openai_x", _FakeProvider("k"))
        assert "openai_x" in svc.usage_stats
        svc.remove_provider("openai_x")
        assert "openai_x" not in svc.usage_stats


# ── ai_routes platform-key resolution + rate limiting (#3) ───────────────────


@pytest.mark.asyncio
class TestAIKeyResolution:
    async def test_rate_limit_disabled_in_tests(self):
        # RATE_LIMIT_ENABLED is false in the test env -> never limited.
        assert await air._system_key_rate_limited("anyone") is False

    async def test_prefers_system_key_for_anonymous(self, monkeypatch):
        monkeypatch.setattr(air.settings, "OPENAI_API_KEY", "sk-sys")
        resolved = await air._resolve_ai_api_key(None, None, "1.2.3.4")
        assert resolved.key == "sk-sys"
        # Platform key -> the plan's ai_assists allowance applies.
        assert resolved.byok is False

    async def test_returns_none_when_no_key_configured(self, monkeypatch):
        monkeypatch.setattr(air.settings, "OPENAI_API_KEY", "")
        resolved = await air._resolve_ai_api_key(None, None, "1.2.3.4")
        assert resolved.key is None
        assert not resolved


# ── byok endpoint auth + stream gating (#6, #7) ──────────────────────────────


@pytest.mark.asyncio
class TestByokEndpointGuards:
    async def test_validate_requires_auth(self, client: AsyncClient):
        r = await client.post(
            "/byok/validate", json={"provider": "openai", "api_key": "sk-x"}
        )
        assert r.status_code in (401, 403)

    async def test_system_health_requires_admin(self, client: AsyncClient):
        r = await client.get("/byok/system/health")
        assert r.status_code in (401, 403)

    async def test_generate_rejects_stream(self, client: AsyncClient, auth_headers: dict, db_session):
        from sqlalchemy import text

        await db_session.execute(
            text(
                "UPDATE users SET subscription_plan='byok', subscription_status='active' "
                "WHERE id = (SELECT \"userId\"::uuid FROM session WHERE token = :token)"
            ),
            {"token": auth_headers["Authorization"].removeprefix("Bearer ")},
        )
        await db_session.commit()
        r = await client.post(
            "/byok/generate",
            headers=auth_headers,
            json={
                "provider": "openai",
                "messages": [{"role": "user", "content": "hi"}],
                "model": "gpt-4o-mini",
                "stream": True,
            },
        )
        assert r.status_code == 400


class TestByokGenerateValidation:
    _VALID = {
        "provider": "openai",
        "messages": [{"role": "user", "content": "hello"}],
        "model": "gpt-4o-mini",
    }

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("provider", "unknown"),
            ("messages", []),
            ("messages", [{"role": "tool", "content": "hello"}]),
            ("messages", [{"role": "user", "content": "  "}]),
            ("messages", [{"role": "user", "content": "hello", "name": "extra"}]),
            ("messages", [{"role": "user", "content": "x"}] * 101),
            ("messages", [{"role": "user", "content": "x" * 70_000}] * 3),
            ("max_tokens", 0),
            ("max_tokens", 32_769),
            ("temperature", -0.1),
            ("temperature", 2.1),
            ("temperature", float("nan")),
        ],
    )
    def test_rejects_invalid_provider_payloads(self, field, value):
        with pytest.raises(ValidationError):
            GenerateWithProviderRequest(**{**self._VALID, field: value})

    def test_accepts_bounded_provider_payload(self):
        request = GenerateWithProviderRequest(
            **self._VALID,
            max_tokens=4096,
            temperature=0.2,
        )
        assert request.messages == self._VALID["messages"]

    @pytest.mark.parametrize(
        "payload",
        [
            {"provider": "unknown", "api_key": "secret"},
            {"provider": "openai", "api_key": ""},
            {"provider": "openai", "api_key": "x" * 10_001},
            {"provider": "openai", "api_key": "secret", "key_name": "x" * 101},
        ],
    )
    def test_rejects_unstoreable_api_key_payloads(self, payload):
        with pytest.raises(ValidationError):
            AddAPIKeyRequest(**payload)

    def test_validation_relay_uses_the_same_key_bounds(self):
        with pytest.raises(ValidationError):
            ValidateAPIKeyRequest(provider="openai", api_key="x" * 10_001)


# ── ai_assists metering: consistent, and never charged to BYOK callers ───────


@pytest.mark.asyncio
class TestAIAssistMetering:
    """The platform allowance must cover every platform-key LLM call — and only
    those. A BYOK caller pays their own provider, so charging them the platform
    allowance would meter money we never spent."""

    async def test_byok_caller_is_not_charged(self, monkeypatch):
        async def _boom(*args, **kwargs):  # pragma: no cover - must not run
            raise AssertionError("BYOK call must not spend the platform allowance")

        monkeypatch.setattr(air.entitlement_service, "enforce_quota", _boom)
        ticket = await air._charge_ai_assist(
            None, "user-1", air.ResolvedAIKey("sk-user-own", True)
        )
        assert ticket is None

    async def test_platform_key_caller_is_charged(self, monkeypatch):
        charged = []

        async def _enforce(dimension, **kwargs):
            charged.append((dimension, kwargs["user_id"]))
            return "ticket"

        async def _plan(_db, _user_id):
            return "free"

        monkeypatch.setattr(air.entitlement_service, "enforce_quota", _enforce)
        monkeypatch.setattr("app.api.job_routes._resolve_user_plan", _plan)
        ticket = await air._charge_ai_assist(
            None, "user-1", air.ResolvedAIKey("sk-platform", False)
        )
        assert ticket == "ticket"
        assert charged == [("ai_assists", "user-1")]

    async def test_anonymous_caller_is_not_charged(self, monkeypatch):
        async def _boom(*args, **kwargs):  # pragma: no cover - must not run
            raise AssertionError("anonymous callers have no plan allowance")

        monkeypatch.setattr(air.entitlement_service, "enforce_quota", _boom)
        assert await air._charge_ai_assist(None, None, air.ResolvedAIKey("sk", False)) is None


class TestAIAssistCoverage:

    def test_every_llm_endpoint_charges_the_allowance(self):
        # Half-applied metering measured almost none of the real spend and made
        # the UX inconsistent (some AI buttons 402, some never did).
        import inspect

        endpoints = [
            air.generate_bullets,
            air.generate_summary,
            air.rewrite_text,
            air.translate_resume,
            air.explain_latex_error,
            air.salary_estimate,
            air.reorder_sections_endpoint,
        ]
        for endpoint in endpoints:
            source = inspect.getsource(endpoint)
            assert "_charge_ai_assist(" in source, endpoint.__name__
            assert "refund_quota(" in source, endpoint.__name__


class TestBYOKAddKeyRejection:
    async def test_rejected_key_returns_typed_422_not_500(self):
        from app.api import byok_routes

        result = {
            "success": False,
            "message": "The provider rejected this API key.",
            "error": "The provider rejected this API key.",
            "validation_details": {"valid": False, "error_kind": "rejected"},
        }
        request = byok_routes.AddAPIKeyRequest(
            provider="openai", api_key="sk-invalid", validate_key=True
        )

        with patch.object(
            byok_routes.api_key_service,
            "add_api_key",
            new=AsyncMock(return_value=result),
        ):
            with pytest.raises(HTTPException) as exc:
                await byok_routes.add_api_key(
                    request=request, db=AsyncMock(), user_id="user-1"
                )

        assert exc.value.status_code == 422
        assert exc.value.detail["error"]["code"] == "byok_key_rejected"
        assert "rejected" in exc.value.detail["error"]["message"].lower()
        assert exc.value.detail["error"]["details"]["error_kind"] == "rejected"

    async def test_storage_failure_is_a_typed_500_not_a_key_rejection(self):
        from app.api import byok_routes

        result = {
            "success": False,
            "message": "Failed to add API key. Please try again.",
            "error": "Failed to add API key. Please try again.",
            "error_kind": "storage",
        }
        request = byok_routes.AddAPIKeyRequest(
            provider="openai", api_key="sk-valid-looking", validate_key=False
        )

        with patch.object(
            byok_routes.api_key_service,
            "add_api_key",
            new=AsyncMock(return_value=result),
        ):
            with pytest.raises(HTTPException) as exc:
                await byok_routes.add_api_key(
                    request=request, db=AsyncMock(), user_id="user-1"
                )

        assert exc.value.status_code == 500
        assert exc.value.detail["error"]["code"] == "byok_key_store_failed"
        assert "rejected" not in exc.value.detail["error"]["message"].lower()

    async def test_provider_outage_is_retryable_not_a_key_rejection(self):
        from app.api import byok_routes

        result = {
            "success": False,
            "message": "The provider could not be reached to validate this key.",
            "error": "The provider could not be reached to validate this key.",
            "error_kind": "network",
            "validation_details": {"valid": False, "error_kind": "network"},
        }
        request = byok_routes.AddAPIKeyRequest(
            provider="openai", api_key="sk-valid-looking", validate_key=True
        )

        with patch.object(
            byok_routes.api_key_service,
            "add_api_key",
            new=AsyncMock(return_value=result),
        ):
            with pytest.raises(HTTPException) as exc:
                await byok_routes.add_api_key(
                    request=request, db=AsyncMock(), user_id="user-1"
                )

        assert exc.value.status_code == 503
        assert exc.value.detail["error"]["code"] == "byok_validation_unavailable"
        assert exc.value.headers == {"Retry-After": "5"}

    async def test_stored_key_failure_result_includes_message_contract(self):
        """Service failures satisfy AddAPIKeyResponse without raising ValidationError."""
        from app.api.byok_routes import AddAPIKeyResponse

        response = AddAPIKeyResponse(
            success=False,
            message="The provider rejected this API key.",
            error="The provider rejected this API key.",
        )
        assert response.success is False
        assert response.message

    async def test_rejected_key_returns_typed_422_over_http(
        self,
        client: AsyncClient,
        auth_headers: dict,
        db_session,
    ):
        """The real route must not turn a provider rejection into a 500."""
        from sqlalchemy import text

        from app.api import byok_routes

        await db_session.execute(
            text(
                "UPDATE users SET subscription_plan='byok', subscription_status='active' "
                "WHERE id = (SELECT \"userId\"::uuid FROM session WHERE token = :token)"
            ),
            {"token": auth_headers["Authorization"].removeprefix("Bearer ")},
        )
        await db_session.commit()

        rejection = AsyncMock(
            return_value={
                "success": False,
                "message": "The provider rejected this API key.",
                "error": "The provider rejected this API key.",
                "error_kind": "rejected",
                "validation_details": {"valid": False, "error_kind": "rejected"},
            }
        )
        with patch.object(byok_routes.api_key_service, "add_api_key", new=rejection):
            response = await client.post(
                "/byok/api-keys",
                headers=auth_headers,
                json={"provider": "openai", "api_key": "sk-invalid", "validate_key": True},
            )

        assert response.status_code == 422
        body = response.json()
        assert body["error"]["code"] == "byok_key_rejected"
        assert "rejected" in body["error"]["message"].lower()
        assert body["error"]["details"]["error_kind"] == "rejected"
        rejection.assert_awaited_once()
