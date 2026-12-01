"""BYOK and resume-engine model catalogs must agree (PB-D06, #2323)."""

from __future__ import annotations

from app.core.config import settings
from app.services.llm_provider_service import AnthropicProvider, OpenAIProvider, OpenRouterProvider
from app.services.resume_engine.provider import configured_models, resolve_provider


def test_openai_byok_catalog_matches_engine_priced_catalog():
    byok = OpenAIProvider("sk-test").get_available_models()
    engine = configured_models("openai")
    assert engine
    assert byok == engine


def test_engine_default_model_is_offered_by_byok():
    spec = resolve_provider("sk-test", None)
    assert spec.model in OpenAIProvider("sk-test").get_available_models()


def test_engine_visible_models_resolve_with_operator_prices():
    for model in configured_models("openai"):
        spec = resolve_provider("sk-test", model, selected_provider="openai")
        assert spec.model == model


def test_unconfigured_provider_models_are_not_advertised_by_engine():
    # Anthropic/OpenRouter have no default prices in this deployment; the BYOK
    # UI may still show their static legacy catalog, but the engine must not
    # claim a model it cannot price.
    assert configured_models("anthropic") == []
    assert configured_models("openrouter") == []
    assert isinstance(AnthropicProvider("sk-ant-test").get_available_models(), list)
    assert isinstance(OpenRouterProvider("sk-or-test").get_available_models(), list)


def test_pricing_catalog_is_single_source_of_truth():
    for key in settings.RESUME_ENGINE_MODEL_PRICING:
        provider, model = key.split(":", 1)
        assert model in configured_models(provider)
